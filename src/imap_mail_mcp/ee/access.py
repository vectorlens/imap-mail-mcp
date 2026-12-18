"""The team edition's access file: an account may open other mailboxes, groups of them, or every one ("*").

[groups]
support = ["support", "shop", "office"]

[access]
"zoe.adams" = ["*"]                   # every mailbox, also ones created later
"support" = ["@support", "invoicing"] # a group and one more mailbox
"""

import re

from imap_mail_mcp.access import (
    ALL,
    AccessFileError,
    Policy,
    access_table,
    account_warnings,
    check_sections,
    everyone_own,
    file_domain,
    mailbox_address,
    read_toml,
)


def parse(text: str, default_domain: str | None, existing: frozenset[str] | None = None) -> Policy:
    errors: list[str] = []
    data = read_toml(text)
    check_sections(data, errors)
    domain = file_domain(data, default_domain, errors)
    open_to_everyone = everyone_own(data, errors)

    def entries(values: object, where: str, groups: dict[str, frozenset[str]] | None) -> frozenset[str]:
        if not isinstance(values, list):
            errors.append(f'{where}: expected a list, e.g. ["shop", "office"]')
            return frozenset()
        result: set[str] = set()
        for value in values:
            if value == ALL:
                result.add(ALL)
            elif isinstance(value, str) and value.startswith("@"):
                if groups is None:
                    errors.append(f"{where}: a group cannot contain another group ({value})")
                elif value[1:] not in groups:
                    errors.append(f"{where}: there is no group {value[1:]!r} in [groups]")
                else:
                    result |= groups[value[1:]]
            else:
                mailbox = mailbox_address(value, where, domain, errors)
                if mailbox:
                    result.add(mailbox)
        return frozenset(result)

    raw_groups = data.get("groups", {})
    groups: dict[str, frozenset[str]] = {}
    if not isinstance(raw_groups, dict):
        errors.append("[groups] must be a table")
    else:
        for name, values in raw_groups.items():
            if not re.match(r"^[a-z0-9_-]+$", name):
                errors.append(f"[groups] {name!r}: a group name may have only lowercase letters, digits, - and _")
            groups[name] = entries(values, f"[groups] {name}", None)

    raw_access = access_table(data, open_to_everyone, errors)
    accounts: dict[str, frozenset[str]] = {}
    if raw_access:
        for name, values in raw_access.items():
            account = mailbox_address(name, f"[access] {name}", domain, errors)
            resolved = entries(values, f"[access] {name}", groups)
            if account is None:
                continue
            if account in accounts:
                errors.append(f"[access] {account} appears twice")
            accounts[account] = resolved

    if errors:
        raise AccessFileError(errors)

    warnings = account_warnings(accounts, existing)
    if existing is not None:
        named = {mailbox for values in accounts.values() for mailbox in values if mailbox != ALL}
        named |= {mailbox for values in groups.values() for mailbox in values if mailbox != ALL}
        for mailbox in sorted(named - existing):
            warnings.append(f"mailbox {mailbox} does not exist on the server (it works once it is created)")
    return Policy(domain=domain, accounts=accounts, warnings=tuple(warnings), everyone_own=open_to_everyone)
