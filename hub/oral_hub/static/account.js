// /setup (first-run, with the one-time code) and /password (change, needs the current passphrase).
// The passphrase goes only from this page to the hub over HTTPS; nothing is stored in the browser.
(function () {
  "use strict";
  var change = location.pathname === "/password";
  var $ = function (id) { return document.getElementById(id); };
  var msg = $("msg");
  function show(text, ok) { msg.textContent = text; msg.className = "msg " + (ok ? "ok" : "err"); }

  if (change) {
    document.title = "修改口令 · oral-coach";
    $("title").textContent = "修改口令";
    $("lead").textContent = "先输入当前口令，再设新口令。修改后其他设备会退出登录。";
    $("code-row").classList.add("hidden");
    $("code").required = false;
    $("current-row").classList.remove("hidden");
    $("current").required = true;
    $("submit").textContent = "修改口令";
    fetch("/api/me", { credentials: "same-origin" }).then(function (r) {
      if (r.status === 401) location.replace("/");
      return r.ok ? r.json() : null;
    }).then(function (me) {
      if (me && me.features && me.features.password_change === false) {
        show("口令写在服务器的配置文件里，只能在服务器上修改。", false);
        $("submit").disabled = true;
      }
    });
  } else {
    var code = new URLSearchParams(location.hash.slice(1)).get("code");
    if (code) { $("code").value = code; history.replaceState(null, "", "/setup"); }
  }

  $("form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var pw = $("password").value, pw2 = $("password2").value;
    if (pw.length < 12) return show("口令至少 12 个字符", false);
    if (pw !== pw2) return show("两次输入的口令不一致", false);
    var body = change ? { current: $("current").value, password: pw, password2: pw2 }
                      : { code: $("code").value.trim(), password: pw, password2: pw2 };
    $("submit").disabled = true;
    show("提交中…", true);
    fetch(change ? "/api/auth/password" : "/api/setup", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Requested-With": "oral-hub" },
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) { return { r: r, data: data }; });
    }).then(function (res) {
      if (res.r.ok) {
        show(change ? "口令已修改" : "设置好了，正在进入…", true);
        setTimeout(function () { location.replace("/"); }, change ? 1200 : 400);
        return;
      }
      var e = (res.data && res.data.error) || {};
      var text = e.message || ("出错了（" + res.r.status + "）");
      if (typeof e.remaining === "number") text += "，还剩 " + e.remaining + " 次";
      if (e.code === "already_set") setTimeout(function () { location.replace("/"); }, 1500);
      show(text, false);
      $("submit").disabled = false;
    }).catch(function () { show("网络出错了，请再试一次", false); $("submit").disabled = false; });
  });
})();
