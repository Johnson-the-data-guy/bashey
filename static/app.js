/* Bashey front-end behaviour. Plain JS; every page works without it except the niceties. */
(function () {
  "use strict";
  var root = document.documentElement;

  function store(key, value) {
    try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); }
    catch (e) { return null; }
  }

  if (window.lucide) window.lucide.createIcons();

  // Theme toggle (dark is default; the choice is remembered)
  document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var dark = root.classList.toggle("dark");
      store("bashey-theme", dark ? "dark" : "light");
      var meta = document.querySelector('meta[name="theme-color"]');
      if (meta) meta.setAttribute("content", dark ? "#0B0B0F" : "#F3EFFF");
    });
  });

  // Toast
  var toastEl = document.getElementById("toast"), toastTimer;
  function toast(msg) {
    if (!toastEl) return;
    toastEl.querySelector(".toast-inner").textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.remove("show"); }, 2200);
  }
  document.querySelectorAll("[data-toast]").forEach(function (el) {
    el.addEventListener("click", function () { toast(el.getAttribute("data-toast")); });
  });

  // Balance show/hide
  var balance = document.querySelector("[data-balance]");
  if (balance) {
    if (store("bashey-hide-balance") === "1") balance.classList.add("is-hidden");
    var eye = balance.querySelector("[data-balance-toggle]");
    eye && eye.addEventListener("click", function () {
      var hidden = balance.classList.toggle("is-hidden");
      store("bashey-hide-balance", hidden ? "1" : "0");
      eye.setAttribute("aria-pressed", hidden ? "true" : "false");
    });
  }

  // Copy buttons
  document.querySelectorAll("[data-copy]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var text = btn.getAttribute("data-copy");
      var done = function () { toast("Copied"); };
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, function () { toast(text); });
      else toast(text);
    });
  });

  // Quick amount chips
  document.querySelectorAll("[data-amount]").forEach(function (chip) {
    chip.addEventListener("click", function () {
      var input = document.getElementById(chip.getAttribute("data-target") || "amount");
      if (input) { input.value = chip.getAttribute("data-amount"); input.focus(); }
    });
  });

  // Forms that must only submit once (money moves)
  document.querySelectorAll("form[data-once]").forEach(function (form) {
    form.addEventListener("submit", function () {
      var b = form.querySelector("button[type=submit]");
      if (b) { b.disabled = true; b.dataset.label = b.innerHTML; b.innerHTML = "Working…"; }
    });
  });

  // Recipient lookup on the send page: show the name once 10 digits are typed.
  var acct = document.getElementById("account");
  var out = document.getElementById("recipient-name");
  if (acct && out) {
    var last = "", seq = 0;
    var check = function () {
      var v = acct.value.replace(/\D/g, "").slice(0, 10);
      if (v !== acct.value) acct.value = v;
      if (v === last) return;
      last = v;
      out.className = "mt-3 min-h-[24px] text-sm muted";
      if (v.length < 10) { out.textContent = ""; return; }
      out.textContent = "Looking up…";
      var mine = ++seq;
      fetch("/send/lookup?account=" + v, { headers: { Accept: "application/json" }, credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (mine !== seq) return;
          if (d.found) { out.className = "mt-3 min-h-[24px] text-sm font-medium text-emerald-600 dark:text-emerald-400"; out.textContent = "✓ " + d.name; }
          else { out.className = "mt-3 min-h-[24px] text-sm text-red-600 dark:text-red-400"; out.textContent = d.error || "Not found"; }
        })
        .catch(function () { if (mine === seq) out.textContent = ""; });
    };
    acct.addEventListener("input", check);
    check();
  }

  // FX page: live preview from the stored rate. The server does the maths (/fx/quote), so the
  // preview always matches what the ledger will do, rounding included.
  var fxForm = document.getElementById("fx-form");
  if (fxForm) {
    var fxFrom = document.getElementById("fx-from"), fxTo = document.getElementById("fx-to");
    var fxAmount = document.getElementById("fx-amount"), fxOut = document.getElementById("fx-preview");
    var fxSymbol = document.getElementById("fx-symbol"), fxSeq = 0, fxTimer;
    var symbols = {};
    try { symbols = JSON.parse(fxForm.getAttribute("data-symbols") || "{}"); } catch (e) { symbols = {}; }
    var fxShow = function (text, tone) {
      fxOut.className = "mt-3 min-h-[24px] text-sm " + (tone === "bad" ? "text-red-600 dark:text-red-400" : tone === "ok" ? "font-medium" : "muted");
      fxOut.textContent = text;
    };
    // The To list never offers the From currency. When From takes the currency To had, the two
    // swap, so To always holds a real currency (never an empty option).
    var fxPrevFrom = fxFrom.value;
    var fxSyncTo = function () {
      var from = fxFrom.value, keep = fxTo.value;
      if (keep === from) keep = fxPrevFrom !== from ? fxPrevFrom : "";
      var choices = Array.prototype.map.call(fxFrom.options, function (o) { return o.value; })
        .filter(function (c) { return c !== from; });
      if (choices.indexOf(keep) < 0) keep = choices[0];
      fxTo.textContent = "";
      choices.forEach(function (c) { fxTo.add(new Option(c, c, c === keep, c === keep)); });
      fxTo.value = keep;
      fxPrevFrom = from;
    };
    var fxUpdate = function () {
      if (symbols[fxFrom.value]) fxSymbol.textContent = symbols[fxFrom.value];
      var picked = fxFrom.options[fxFrom.selectedIndex], avail = document.getElementById("fx-available");
      if (picked && avail) avail.textContent = picked.getAttribute("data-available") || "";
      clearTimeout(fxTimer);
      var v = fxAmount.value.trim();
      if (!v) { fxSeq++; fxShow("", "muted"); return; }
      if (fxFrom.value === fxTo.value) { fxSeq++; fxShow("Choose two different currencies", "bad"); return; }
      fxTimer = setTimeout(function () {
        var mine = ++fxSeq;
        var qs = "from=" + encodeURIComponent(fxFrom.value) + "&to=" + encodeURIComponent(fxTo.value) + "&amount=" + encodeURIComponent(v);
        fetch("/fx/quote?" + qs, { headers: { Accept: "application/json" }, credentials: "same-origin" })
          .then(function (r) { return r.json(); })
          .then(function (d) {
            if (mine !== fxSeq) return;
            if (!d.ok) { fxShow(d.error || "Can't convert that amount", "bad"); return; }
            if (d.warning) { fxShow("You'd receive " + d.receive + " · " + d.warning, "bad"); return; }
            fxShow("You'll receive " + d.receive + " · " + d.rate, "ok");
          })
          .catch(function () { if (mine === fxSeq) fxShow("", "muted"); });
      }, 250);
    };
    fxFrom.addEventListener("input", fxSyncTo);
    fxFrom.addEventListener("change", fxSyncTo);
    [fxFrom, fxTo, fxAmount].forEach(function (el) {
      el.addEventListener("input", fxUpdate);
      el.addEventListener("change", fxUpdate);
    });
    fxSyncTo();  // also covers a From value the browser restored on back/forward
    fxUpdate();
  }

  // Profile menu: close on outside click or Escape (opening/closing itself is native <details>).
  document.querySelectorAll("details[data-menu]").forEach(function (menu) {
    document.addEventListener("click", function (ev) {
      if (menu.open && !menu.contains(ev.target)) menu.open = false;
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && menu.open) { menu.open = false; menu.querySelector("summary").focus(); }
    });
  });

  // Transaction summary sheet (activity page). Without JS, rows are plain links to the receipt.
  var sheet = document.getElementById("sheet");
  if (sheet) {
    var body = sheet.querySelector(".sheet-body"), lastFocus = null;
    var closeSheet = function () {
      sheet.classList.add("hidden");
      sheet.classList.remove("open");
      document.body.style.overflow = "";
      if (lastFocus) lastFocus.focus();
    };
    document.querySelectorAll("[data-sheet]").forEach(function (row) {
      row.addEventListener("click", function (ev) {
        var tpl = document.getElementById(row.getAttribute("data-sheet"));
        if (!tpl || ev.metaKey || ev.ctrlKey || ev.shiftKey) return;  // allow open-in-new-tab
        ev.preventDefault();
        lastFocus = row;
        body.innerHTML = "";
        body.appendChild(tpl.content.cloneNode(true));
        sheet.classList.remove("hidden");
        requestAnimationFrame(function () { sheet.classList.add("open"); });
        document.body.style.overflow = "hidden";
        if (window.lucide) window.lucide.createIcons();
        var close = sheet.querySelector("button[data-sheet-close]");
        if (close) close.focus();
      });
    });
    sheet.querySelectorAll("[data-sheet-close]").forEach(function (el) { el.addEventListener("click", closeSheet); });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !sheet.classList.contains("hidden")) closeSheet();
    });
  }

  // Reveal on scroll
  var items = document.querySelectorAll(".reveal");
  if ("IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); } });
    }, { rootMargin: "0px 0px -6% 0px" });
    items.forEach(function (el, i) { el.style.transitionDelay = Math.min(i * 40, 240) + "ms"; io.observe(el); });
  } else {
    items.forEach(function (el) { el.classList.add("in"); });
  }

  // Animate snapshot bars after paint
  requestAnimationFrame(function () {
    document.querySelectorAll("[data-bar]").forEach(function (b) { b.style.width = b.getAttribute("data-bar") + "%"; });
  });
})();
