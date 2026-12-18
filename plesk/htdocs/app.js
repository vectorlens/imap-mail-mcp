(function () {
  var root = document.getElementById('imm');
  if (!root) return;

  // Plesk checks this token on every POST to the panel.
  var token = document.getElementById('forgery_protection_token') ||
    document.querySelector('meta[name="forgery_protection_token"]');
  root.querySelectorAll('form[method="post"]').forEach(function (form) {
    if (!token || form.querySelector('input[name="forgery_protection_token"]')) return;
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'forgery_protection_token';
    input.value = token.content;
    form.appendChild(input);
  });

  // Copy buttons: the clipboard API, or execCommand where it is blocked.
  root.querySelectorAll('[data-copy]').forEach(function (button) {
    button.addEventListener('click', function () {
      var field = button.parentNode.querySelector('input');
      var label = button.textContent;
      var done = function () {
        button.textContent = 'Copied';
        setTimeout(function () { button.textContent = label; }, 2000);
      };
      var fallback = function () {
        field.select();
        document.execCommand('copy');
        done();
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(field.value).then(done, fallback);
      } else {
        fallback();
      }
    });
  });

  // A link to a step (#step-claude) opens it.
  var opened = location.hash && document.getElementById(location.hash.slice(1));
  if (opened) {
    var details = opened.querySelector('details');
    if (details) details.open = true;
    opened.scrollIntoView();
  }

  // Back from Claude, ChatGPT or the DNS provider: show the server's current state, unless a form is half filled.
  var dirty = false;
  root.addEventListener('input', function () { dirty = true; });
  var hiddenAt = 0;
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden') {
      hiddenAt = Date.now();
    } else if (!dirty && hiddenAt && Date.now() - hiddenAt > 3000) {
      location.reload();
    }
  });
})();
