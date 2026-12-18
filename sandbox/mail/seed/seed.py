#!/usr/bin/env python3
"""Synthetic mailboxes for the sandbox (runs inside the mail container, Python 3.9).

The structure follows profile.tsv, a synthetic profile of an invented outdoor-gear retailer: every mailbox, every folder with its
subscription, and a scaled-down number of messages with the profile's share of unread ones. Flags and keywords are
the ones Thunderbird leaves (NonJunk, Junk, $Forwarded, \\Answered). Hand-written fixture messages for the tests sit
on top. The first `reset` builds everything and keeps a snapshot; later ones restore the snapshot in seconds.

  seed.py reset [--rebuild]          restore (or build) the seeded state
  seed.py password <user> <pass>     change a mailbox password, IMAP and SMTP together (as Plesk does)
  seed.py add <user> <pass>          add a mailbox
  seed.py remove <user>              delete a mailbox
  seed.py large <user> <count> [seed]   a large INBOX for search measurements
"""

import base64
import grp
import hashlib
import io
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

DOMAIN = "example.com"
ROOT = "/var/qmail/mailnames"
USERDB = "/var/lib/plesk/mail/userdb/userdb.db"
PASSWD = "/etc/dovecot/plesk-users.passwd"
VMAILBOX = "/etc/postfix/vmailbox"
SASLDB = "/etc/sasl2/sasldb2"
SNAPSHOT_DIR = "/var/qmail"
HERE = os.path.dirname(os.path.abspath(__file__))
CET = timezone(timedelta(hours=1))
POPUSER = 30


def accounts():
    with open(os.path.join(HERE, "accounts.json"), encoding="utf-8") as handle:
        return json.load(handle)


def profile():
    """[(user, folder, subscribed, messages, unseen, vsize)] from profile.tsv."""
    rows = []
    with open(os.path.join(HERE, "profile.tsv"), encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("#") or not line.strip():
                continue
            address, folder, subscribed, messages, unseen, vsize = line.rstrip("\n").split("\t")
            rows.append((address.split("@")[0], folder, subscribed == "sub", int(messages), int(unseen), int(vsize)))
    return rows


def password_for(user):
    return accounts().get(user, {}).get("password", "Test-%s-2026" % user)


def run(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL)


# --- mailboxes -----------------------------------------------------------------------------------------------


def write_passwd(passwords):
    lines = ["%s@%s:{PLAIN}%s" % (user, DOMAIN, password) for user, password in sorted(passwords.items())]
    tmp = PASSWD + ".tmp"
    with open(tmp, "w") as handle:
        handle.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    # Dovecot reloads a passwd-file when its mtime (whole seconds) or size changes: a change within the same second
    # and of the same length would go unnoticed.
    if os.path.exists(PASSWD):
        stamp = max(time.time(), os.stat(PASSWD).st_mtime + 1)
        os.utime(tmp, (stamp, stamp))
    os.replace(tmp, PASSWD)
    # Plesk changes the IMAP and the SMTP password together; SMTP checks its own store (sasldb here).
    if os.path.exists(SASLDB):
        os.remove(SASLDB)
    for user, password in sorted(passwords.items()):
        subprocess.run(["saslpasswd2", "-p", "-c", "-f", SASLDB, "-u", DOMAIN, user],
                       input=password.encode(), check=True)
    if os.path.exists(SASLDB):
        os.chown(SASLDB, 0, grp.getgrnam("postfix").gr_gid)
        os.chmod(SASLDB, 0o640)


def read_passwd():
    result = {}
    if os.path.exists(PASSWD):
        for line in open(PASSWD):
            if ":" in line:
                address, secret = line.strip().split(":", 1)
                result[address.split("@")[0]] = secret.replace("{PLAIN}", "")
    return result


def sync_mailboxes(passwords):
    write_passwd(passwords)
    db = sqlite3.connect(USERDB)
    db.execute("delete from mailbox_quota where domain_name = ?", (DOMAIN,))
    db.executemany(
        "insert into mailbox_quota (domain_name, mailbox_name, quota) values (?, ?, '0B')",
        [(DOMAIN, user) for user in passwords],
    )
    db.commit()
    db.close()
    with open(VMAILBOX, "w") as handle:
        handle.write("".join("%s@%s OK\n" % (user, DOMAIN) for user in sorted(passwords)))
    run("postfix", "reload")
    for user in passwords:
        home = os.path.join(ROOT, DOMAIN, user)
        if not os.path.isdir(home):
            os.makedirs(os.path.join(home, "Maildir"))
            for path in (home, os.path.join(home, "Maildir")):
                os.chown(path, POPUSER, POPUSER)


def folder_dir(user, folder):
    maildir = os.path.join(ROOT, DOMAIN, user, "Maildir")
    if folder == "INBOX":
        return maildir
    return os.path.join(maildir, "." + folder[len("INBOX."):])


_counter = [0]


def deliver(user, folder, message, when, flags="S", keywords=""):
    """Writes one message straight into the Maildir, with its arrival time as the file's mtime.

    `keywords` are Maildir keyword letters (a = first line of dovecot-keywords, and so on).
    """
    directory = os.path.join(folder_dir(user, folder), "cur")
    os.makedirs(directory, exist_ok=True)
    data = message if isinstance(message, bytes) else message.as_bytes()
    _counter[0] += 1
    stamp = int(when.timestamp())
    name = "%d.M%dP%d.seed,S=%d:2,%s%s" % (stamp, _counter[0], os.getpid(), len(data), "".join(sorted(flags)), keywords)
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(data)
    os.utime(path, (stamp, stamp))
    os.chown(path, POPUSER, POPUSER)


# Thunderbird's keywords, in the order a dovecot-keywords file of a Thunderbird user typically lists them.
KEYWORDS = ["NonJunk", "Junk", "$Forwarded", "$MDNSent", "$label1"]


def write_keywords(user):
    for base, dirs, _ in os.walk(os.path.join(ROOT, DOMAIN, user, "Maildir")):
        if os.path.basename(base) in ("cur", "new", "tmp"):
            continue
        with open(os.path.join(base, "dovecot-keywords"), "w") as handle:
            handle.write("".join("%d %s\n" % (number, keyword) for number, keyword in enumerate(KEYWORDS)))


def fix_owner(user):
    for base, dirs, files in os.walk(os.path.join(ROOT, DOMAIN, user)):
        for name in dirs + files:
            os.lchown(os.path.join(base, name), POPUSER, POPUSER)
        os.lchown(base, POPUSER, POPUSER)


# --- content -------------------------------------------------------------------------------------------------


def day(d, hour=10, minute=0):
    return datetime(2026, 11, d, hour, minute, tzinfo=CET)


def message(sender, to, subject, body, when, msgid, cc=None, reply_to=None, references=None, charset="utf-8"):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Date"] = format_datetime(when)
    msg["Message-ID"] = msgid
    if reply_to:
        msg["In-Reply-To"] = reply_to
        msg["References"] = references or reply_to
    msg.set_content(body, charset=charset)
    return msg


def pdf(text):
    """A one-page PDF whose text a PDF reader can extract (Helvetica, so accented letters lose their accents)."""
    text = unicodedata.normalize("NFKD", text.replace("ł", "l").replace("Ł", "L")).encode("ascii", "ignore").decode()
    stream = "BT /F1 12 Tf 50 750 Td (%s) Tj ET" % text.replace("(", "[").replace(")", "]")
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        "<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(("%d 0 obj\n%s\nendobj\n" % (number, body)).encode("latin-1"))
    xref = out.tell()
    out.write(("xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)).encode())
    for offset in offsets:
        out.write(("%010d 00000 n \n" % offset).encode())
    out.write(("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)).encode())
    return out.getvalue()


def _zip(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, content in files:
            archive.writestr(name, content)
    return out.getvalue()


RELS = '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">%s</Relationships>'


def docx(paragraphs):
    body = "".join("<w:p><w:r><w:t>%s</w:t></w:r></w:p>" % text for text in paragraphs)
    return _zip([
        ("[Content_Types].xml",
         '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
         '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'),
        ("_rels/.rels", RELS % '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'),
        ("word/document.xml",
         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>%s</w:body></w:document>' % body),
    ])


def xlsx(rows):
    def cell(value):
        if isinstance(value, (int, float)):
            return "<c><v>%s</v></c>" % value
        return '<c t="inlineStr"><is><t>%s</t></is></c>' % value

    sheet = "".join("<row>%s</row>" % "".join(cell(value) for value in row) for row in rows)
    return _zip([
        ("[Content_Types].xml",
         '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
         '<Default Extension="xml" ContentType="application/xml"/>'
         '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
         '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'),
        ("_rels/.rels", RELS % '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'),
        ("xl/workbook.xml",
         '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Summary" sheetId="1" r:id="rId1"/></sheets></workbook>'),
        ("xl/_rels/workbook.xml.rels", RELS % '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'),
        ("xl/worksheets/sheet1.xml",
         '<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>%s</sheetData></worksheet>' % sheet),
    ])


# 1x1 red PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)

WORDS = (
    "order invoice delivery parcel return refund exchange warranty customer store warehouse stock deadline payment "
    "discount quote contract meeting report tent backpack sleeping bag jacket boots stove lantern rope harness "
    "carabiner poles gaiters fleece rental repair booking deposit club trail weekend courier tracking pallet supplier "
    "please thanks regards hello confirm attached urgent tomorrow today week month size colour sample catalogue"
).split()
SENDERS = (
    ["customer%d@buyers.test" % n for n in range(400)]
    + ["supplier%d@suppliers.test" % n for n in range(60)]
    + ["notifications@gearlist.test", "noreply@bergmarkt.test", "billing@parcelline.test", "newsletter@trailnews.test"]
)
OUTGOING = ("INBOX.Sent", "INBOX.Drafts", "INBOX.[Gmail].Gesendet", "INBOX.[Gmail].Enviados")


def filler(rng, user, folder, number, when):
    """A plausible message for the background volume: mostly HTML notifications, some plain mail, a few PDFs."""
    words = " ".join(rng.choice(WORDS) for _ in range(rng.randint(30, 400)))
    msg = EmailMessage()
    outgoing = folder in OUTGOING
    msg["From"] = "%s@%s" % (user, DOMAIN) if outgoing else rng.choice(SENDERS)
    msg["To"] = rng.choice(SENDERS) if outgoing else "%s@%s" % (user, DOMAIN)
    msg["Subject"] = "%s – %s %d" % (rng.choice(WORDS).capitalize(), rng.choice(WORDS), 10000 + number)
    msg["Date"] = format_datetime(when)
    msg["Message-ID"] = make_msgid(domain="filler.test")
    msg.set_content(words)
    if rng.random() < 0.6:
        msg.add_alternative("<html><body><p>%s</p><table><tr><td>%s</td></tr></table></body></html>"
                            % (words, rng.choice(WORDS)), subtype="html")
    if rng.random() < 0.15:
        msg.add_attachment(pdf("Document %d %s" % (number, rng.choice(WORDS))), maintype="application",
                           subtype="pdf", filename="document_%d.pdf" % number)
    return msg


def flags_for(rng, folder, unread):
    """Flags and keyword letters in plausible proportions for a Thunderbird user (a=NonJunk b=Junk c=$Forwarded)."""
    if folder == "INBOX.Drafts":
        return ("D" if unread else "DS"), ""
    if folder in ("INBOX.Sent",):
        return ("RS" if rng.random() < 0.05 else "S"), ("c" if rng.random() < 0.01 else "")
    flags = "" if unread else "S"
    roll = rng.random()
    if not unread and roll < 0.10:
        flags += "R"
    if rng.random() < 0.003:
        flags += "F"
    keywords = "a" if roll < 0.78 else ("b" if roll < 0.86 else "")
    if rng.random() < 0.02:
        keywords += "c"
    return flags, keywords


def background(rng):
    """Scaled-down volume for every folder of every mailbox, with the folder's share of unread messages. It all
    predates November 2026, the month of the fixtures."""
    caps = {"INBOX": 12, "INBOX.Sent": 6}
    start = datetime(2025, 1, 1, tzinfo=CET)
    for user, folder, _, messages, unseen, _ in profile():
        count = min(messages, caps.get(folder, 4))
        unread = int(round(count * unseen / messages)) if messages else 0
        for number in range(count):
            when = start + timedelta(days=rng.randint(0, 660), minutes=rng.randint(0, 1440))
            flags, keywords = flags_for(rng, folder, number < unread)
            deliver(user, folder, filler(rng, user, folder, number, when), when, flags=flags, keywords=keywords)


def seed_fixtures():
    """Known messages the tests look for. All dated November 2026."""
    Z = "zoe.adams@example.com"
    ZOE = "Zoë Adams <%s>" % Z
    CLUB = "Grace Okafor <grace.okafor@summit-club.test>"

    deliver("zoe.adams", "INBOX", message(
        "Mara Lindqvist <mara@cobalt-packs.test>", ZOE, "Wholesale offer – Cobalt Packs 2027 range",
        "Hello Zoë,\n\nour 2027 range of daypacks is ready. Stockists who order 40 packs or more get 8% off list "
        "price. Offer code: COBALT-TRADE-27.\n\nBest regards,\nMara Lindqvist", day(3, 9, 15),
        "<seed-offer@cobalt-packs.test>"),
        day(3, 9, 15), flags="", keywords="a")
    first = message(CLUB, ZOE, "Order WEB/2026/4471 – delivery date",
                    "Hi Zoë,\nour club trip starts on the 21st. Can order WEB/2026/4471 (eight two-person tents) "
                    "reach us before then?\nGrace",
                    day(10, 8, 0), "<seed-thread-1@summit-club.test>")
    deliver("zoe.adams", "INBOX", first, day(10, 8, 0), flags="RS", keywords="a")
    reply = message(ZOE, CLUB, "Re: Order WEB/2026/4471 – delivery date",
                    "Hi Grace,\nthe tents leave our warehouse on Monday and should arrive by the 18th.\nZoë\n\n"
                    "> Can order WEB/2026/4471 (eight two-person tents) reach us before then?",
                    day(10, 11, 30), "<seed-thread-2@example.com>", reply_to="<seed-thread-1@summit-club.test>")
    deliver("zoe.adams", "INBOX.Sent", reply, day(10, 11, 30))
    third = message(CLUB, ZOE, "Re: Order WEB/2026/4471 – delivery date",
                    "Great, thank you. One of the tents should be the green one, not the grey; can you swap it?\nGrace",
                    day(11, 7, 45), "<seed-thread-3@summit-club.test>", reply_to="<seed-thread-2@example.com>",
                    references="<seed-thread-1@summit-club.test> <seed-thread-2@example.com>")
    deliver("zoe.adams", "INBOX", third, day(11, 7, 45), flags="", keywords="a")

    invoice = message("Larchmont Fabrics <billing@larchmont-fabrics.test>", ZOE, "Invoice INV-58213",
                      "Please find attached the invoice for the October ripstop delivery.", day(14, 12, 0),
                      "<seed-invoice-58213@larchmont-fabrics.test>")
    invoice.add_attachment(pdf("Invoice INV-58213 total due 4,870.25 EUR payable by 2026-12-14"),
                           maintype="application", subtype="pdf", filename="INV-58213.pdf")
    deliver("zoe.adams", "INBOX", invoice, day(14, 12, 0), keywords="a")

    damage = message("Warehouse <warehouse@example.com>", ZOE, "Photos of the crushed pallet and damage report",
                     "Attached: a photo, the damage report, the returns summary and today's stock levels.",
                     day(17, 15, 20), "<seed-damage@example.com>")
    damage.add_attachment(PNG, maintype="image", subtype="png", filename="crushed_pallet.png")
    damage.add_attachment(docx(["Damage report DR-0917", "Pallet crushed on arrival; item: trekking pole set TP-40."]),
                          maintype="application",
                          subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
                          filename="damage_report.docx")
    damage.add_attachment(xlsx([["SKU", "Qty", "Reason"], ["TP-40", 3, "damaged"], ["SB-12", 1, "return"]]),
                          maintype="application",
                          subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          filename="returns_summary.xlsx")
    damage.add_attachment("SKU;stock\nTP-40;86\nSB-12;214\n".encode("utf-8"), maintype="text", subtype="csv",
                          filename="stock_levels.csv")
    deliver("zoe.adams", "INBOX", damage, day(17, 15, 20), keywords="a")

    # A Czech print shop that still sends ISO-8859-2.
    latin2 = message("Tiskárna Lipová <zakazky@tiskarna-lipova.test>", ZOE, "Kontrola nátisku – středa",
                     "Prosíme o schválení nátisku jarního katalogu. Místo: dílna Lipová, 10:00.",
                     day(20, 16, 0), "<seed-latin2@tiskarna-lipova.test>", charset="iso-8859-2")
    deliver("zoe.adams", "INBOX", latin2, day(20, 16, 0))

    newsletter = EmailMessage()
    newsletter["From"] = "Gearlist Sellers <newsletter@gearlist.test>"
    newsletter["To"] = Z
    newsletter["Subject"] = "What's new for Gearlist sellers – November"
    newsletter["Date"] = format_datetime(day(21, 6, 0))
    newsletter["Message-ID"] = "<seed-newsletter@gearlist.test>"
    newsletter.set_content("<html><body><h1>What's new</h1><p>Sponsored listings now <b>10% cheaper</b>.</p>"
                           "<p><a href='https://gearlist.test/ads'>Learn more</a></p></body></html>", subtype="html")
    deliver("zoe.adams", "INBOX", newsletter, day(21, 6, 0), keywords="a")
    deliver("zoe.adams", "INBOX", message(
        "Ravi Menon <ravi@odbiorca.test>", ZOE, "Request for the 2027 trade price list",
        "Hello,\nplease send us your 2027 trade price list for tents and sleeping bags.\nRavi", day(27, 9, 30),
        "<seed-pricelist@odbiorca.test>", cc="Jo Fletcher <jo@odbiorca.test>"), day(27, 9, 30), flags="", keywords="a")
    deliver("zoe.adams", "INBOX.Payroll – Gehälter", message(
        "Ledgerwise Payroll <payroll@ledgerwise.test>", ZOE, "Payroll run – November 2026",
        "The November payroll is ready for your approval by the 28th.", day(24, 10, 0),
        "<seed-payroll@ledgerwise.test>"), day(24, 10, 0))
    deliver("zoe.adams", "INBOX.Drafts", message(
        ZOE, "mara@cobalt-packs.test", "Re: Wholesale offer – Cobalt Packs 2027 range",
        "Draft reply saved by Thunderbird.", day(25, 12, 0), "<seed-draft-tb@example.com>"), day(25, 12, 0), flags="DS")

    for number, (folder, subject, when, flags) in enumerate([
        ("INBOX", "Complaint about order 70412 – zip broken on arrival", day(5, 9), ""),
        ("INBOX", "Question about returning order 70455", day(12, 13), "S"),
        ("INBOX", "Gearlist case: parcel for order 70498 not received", day(26, 18), "FS"),
        ("INBOX.Resolved", "Decision: warranty claim W-3307 accepted", day(2, 11), "S"),
        ("INBOX.Reviews.Rezensionen", "Negative review – listing LST-88210", day(8, 20), "S"),
    ]):
        deliver("support", folder, message("Customer %d <customer%d@buyers.test>" % (number, number),
                                           "support@example.com", subject,
                                           "Ticket text: %s.\nTicket number HELP-%04d." % (subject, number),
                                           when, "<seed-support-%d@buyers.test>" % number), when, flags=flags,
                keywords="a")

    for number, (folder, subject, when) in enumerate([
        ("INBOX", "Is EAN 5060000000017 back in stock?", day(6, 10)),
        ("INBOX", "Invoice for web order 61204", day(15, 14)),
        ("INBOX.Marketplaces.Gearlist", "Gearlist: new order 88415", day(18, 9)),
        ("INBOX.Returns.Rücksendungen DE", "Rücksendung – Bestellung 61190", day(19, 17)),
    ]):
        deliver("shop", folder, message("Shop customer %d <shopper%d@buyers.test>" % (number, number),
                                        "shop@example.com", subject, "Message: %s." % subject, when,
                                        "<seed-shop-%d@buyers.test>" % number), when, flags="S", keywords="a")

    singles = [
        ("office", "INBOX", "Courier: consolidated invoice for November", "billing@parcelline.test"),
        ("office", "INBOX.Utilities", "Energy invoice 11/2026", "accounts@gridpower.test"),
        ("office", "INBOX.Archive.Press kit ", "Press kit 2024, final files", "press@example.com"),
        ("office", "INBOX.[Gmail].Papierkorb", "Message from the Gmail import", "import@gmail.test"),
        ("finance", "INBOX", "Invoice INV-90311 – software licences", "billing@software.test"),
        ("trade", "INBOX", "Trade order T-2026-118", "purchasing@outfitters.test"),
        ("nina.patel", "INBOX.Sent", "Pro forma for the sample run", "nina.patel@example.com"),
        ("hannah.kim", "INBOX", "Reminder for Hannah's old mailbox", "reminders@bank.test"),
        ("emma.carter", "INBOX", "Sales plan Q1 2027", "planning@example.com"),
        ("it", "INBOX", "Server backup – report", "backups@example.com"),
        ("liam.brooks", "INBOX", "Quote for container freight", "quotes@freightco.test"),
        ("oscar.reid", "INBOX", "Search ads campaign – results", "ads@agency.test"),
        ("trade", "INBOX.Händler", "Bergmarkt: commission change", "partners@bergmarkt.test"),
        ("workshop", "INBOX", "Repair ticket RPR-311", "customer@repairs.test"),
    ]
    for number, (user, folder, subject, sender) in enumerate(singles):
        when = day(1 + number, 12)
        deliver(user, folder, message(sender, "%s@%s" % (user, DOMAIN), subject,
                                      "Text: %s." % subject, when, "<seed-single-%d@fixture.test>" % number),
                when, flags="S")


def build():
    rows = profile()
    users = sorted({row[0] for row in rows})
    domain_dir = os.path.join(ROOT, DOMAIN)
    if os.path.isdir(domain_dir):
        shutil.rmtree(domain_dir)
    os.makedirs(domain_dir)
    os.chown(domain_dir, POPUSER, POPUSER)
    sync_mailboxes({user: password_for(user) for user in users})
    for user in users:
        address = "%s@%s" % (user, DOMAIN)
        own = [row for row in rows if row[0] == user]
        folders = [row[1] for row in own if row[1] != "INBOX"]
        if folders:
            run("doveadm", "mailbox", "create", "-u", address, *folders)
        subscribed = [row[1] for row in own if row[2]]
        unsubscribed = [row[1] for row in own if not row[2]]
        if subscribed:
            run("doveadm", "mailbox", "subscribe", "-u", address, *subscribed)
        if unsubscribed:
            run("doveadm", "mailbox", "unsubscribe", "-u", address, *unsubscribed)
    background(random.Random(2026))
    seed_fixtures()
    for user in users:
        write_keywords(user)
        fix_owner(user)
        run("doveadm", "force-resync", "-u", "%s@%s" % (user, DOMAIN), "*")
    snapshot()


STATE_FILES = [PASSWD, SASLDB, VMAILBOX, USERDB]


def snapshot_path():
    """One snapshot per version of the seed: editing the seed or the profile rebuilds on the next reset."""
    digest = hashlib.sha256()
    for name in ("seed.py", "profile.tsv", "accounts.json"):
        with open(os.path.join(HERE, name), "rb") as handle:
            digest.update(handle.read())
    return os.path.join(SNAPSHOT_DIR, "seed-snapshot-%s.tar" % digest.hexdigest()[:12])


def snapshot():
    for old in os.listdir(SNAPSHOT_DIR):
        if old.startswith("seed-snapshot"):
            os.remove(os.path.join(SNAPSHOT_DIR, old))
    with tarfile.open(snapshot_path(), "w") as archive:
        archive.add(os.path.join(ROOT, DOMAIN), arcname="mailnames")
        for path in STATE_FILES:
            archive.add(path, arcname="state" + path)


def restore():
    domain_dir = os.path.join(ROOT, DOMAIN)
    shutil.rmtree(domain_dir, ignore_errors=True)
    with tarfile.open(snapshot_path()) as archive:
        if hasattr(tarfile, "fully_trusted_filter"):
            archive.extraction_filter = tarfile.fully_trusted_filter
        for member in archive.getmembers():
            if member.name.startswith("mailnames"):
                member.name = DOMAIN + member.name[len("mailnames"):]
                archive.extract(member, ROOT)
            else:
                member.name = member.name[len("state/"):]
                archive.extract(member, "/")
    run("postfix", "reload")


def reset(rebuild):
    if rebuild or not os.path.exists(snapshot_path()):
        build()
    else:
        restore()


# --- a large mailbox for search measurements -----------------------------------------------------------------

# Message counts per size bucket of a busy shared inbox (invented): <4k <16k <64k <256k <1M <4M <16M >=16M.
SIZE_BUCKETS = [600, 7500, 25000, 3500, 1500, 800, 450, 100]
BUCKET_RANGES = [(1500, 4096), (4096, 16384), (16384, 65536), (65536, 262144), (262144, 1048576),
                 (1048576, 4194304), (4194304, 16777216), (16777216, 25000000)]


def large(user, count, seed=7, cap=None):
    """An INBOX with SIZE_BUCKETS' distribution scaled to `count` messages; `cap` limits single messages (bytes)."""
    rng = random.Random(seed)
    passwords = read_passwd()
    if user not in passwords:
        passwords[user] = password_for(user)
        sync_mailboxes(passwords)
    total_real = sum(SIZE_BUCKETS)
    start = datetime(2025, 1, 1, tzinfo=CET)
    span = (datetime(2026, 11, 30, tzinfo=CET) - start).total_seconds()
    sizes = []
    for bucket, amount in enumerate(SIZE_BUCKETS):
        low, high = BUCKET_RANGES[bucket]
        sizes += [rng.randint(low, high) for _ in range(int(round(amount * count / total_real)))]
    rng.shuffle(sizes)
    total = 0
    began = time.time()
    for number, size in enumerate(sizes):
        if cap:
            size = min(size, cap)
        when = start + timedelta(seconds=span * number / len(sizes))
        # Below 64 KB a message is text: an HTML notification with markup, its plain part a third of it
        # (marketplaces, couriers, shops). Above, up to 40 KB of text and the rest an attachment.
        text_bytes = size if size < 65536 else rng.randint(8000, 40000)
        words = []
        length = 0
        while length < text_bytes * 0.25:
            word = rng.choice(WORDS)
            words.append(word)
            length += len(word.encode()) + 1
        text = " ".join(words)
        if number % 1000 == 0:
            text += " NEEDLE-%06d" % number
        cells = "".join('<tr><td style="padding:4px;border:1px solid #ddd">%s</td><td style="padding:4px">%s</td></tr>'
                        % (rng.choice(WORDS), rng.choice(WORDS)) for _ in range(max(1, int(text_bytes * 0.5) // 90)))
        html = ('<html><head><style>body{font-family:Arial}</style></head><body><div class="content"><p>%s</p>'
                '<table cellpadding="0" cellspacing="0">%s</table></div></body></html>' % (text, cells))
        msg = EmailMessage()
        msg["From"] = rng.choice(SENDERS)
        msg["To"] = "%s@%s" % (user, DOMAIN)
        msg["Subject"] = "%s %s nr %d" % (rng.choice(WORDS).capitalize(), rng.choice(WORDS), 100000 + number)
        msg["Date"] = format_datetime(when)
        msg["Message-ID"] = make_msgid(domain="large.test")
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        rest = size - len(msg.as_bytes())
        if size >= 65536 and rest > 2048:
            # Attachments carry most of the volume of big messages: incompressible bytes, base64-encoded.
            msg.add_attachment(os.urandom(int(rest * 0.74)), maintype="application", subtype="pdf",
                               filename="attachment_%d.pdf" % number)
        raw = msg.as_bytes()
        total += len(raw)
        flags, keywords = flags_for(rng, "INBOX", False)
        deliver(user, "INBOX", raw, when, flags=flags, keywords=keywords)
        if number and number % 5000 == 0:
            print("%d messages, %.1f MB, %.0f s" % (number, total / 1e6, time.time() - began), flush=True)
    write_keywords(user)
    fix_owner(user)
    print("done: %d messages, %.1f MB in %.0f s" % (len(sizes), total / 1e6, time.time() - began))


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "reset":
        reset("--rebuild" in sys.argv)
    elif command == "password":
        passwords = read_passwd()
        passwords[sys.argv[2]] = sys.argv[3]
        write_passwd(passwords)
        # Dovecot looks at a passwd-file at most once a second: a login in the same second still sees the old one.
        time.sleep(1.1)
    elif command == "add":
        passwords = read_passwd()
        passwords[sys.argv[2]] = sys.argv[3]
        sync_mailboxes(passwords)
        fix_owner(sys.argv[2])
    elif command == "remove":
        passwords = read_passwd()
        passwords.pop(sys.argv[2], None)
        sync_mailboxes(passwords)
        shutil.rmtree(os.path.join(ROOT, DOMAIN, sys.argv[2]), ignore_errors=True)
    elif command == "large":
        cap = int(sys.argv[5]) if len(sys.argv) > 5 else None
        large(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]) if len(sys.argv) > 4 else 7, cap)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
