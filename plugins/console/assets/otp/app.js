// ciallo-bot 动态码：本地 TOTP，密钥只存在浏览器里。
// 一个主账户（登录 ciallo-bot 用）+ 任意多个附加账户（和登录无关）。
(function () {
  "use strict";

  var PERIOD = 30;
  var DIGITS = 6;
  var K_MAIN = ["cbot.otp.secret", "cbot.otp.label"];
  var K_EXTRA_OLD = ["cbot.otp.extra", "cbot.otp.extra.label"];
  var K_EXTRAS = "cbot.otp.extras";
  var MAX_EXTRAS = 20;

  function el(id) {
    return document.getElementById(id);
  }

  var pair = el("pair");
  var codeBox = el("code");
  var digits = el("digits");
  var bar = el("bar-fill");
  var remain = el("remain");
  var status = el("status");
  var reset = el("reset");
  var input = el("secret-input");
  var error = el("pair-error");
  var account = el("account");
  var extraList = el("extra-list");
  var extraAdd = el("extra-add");

  var main = { secret: "", label: "" };
  var extras = [];
  var mainCounter = -1;

  function base32Decode(text) {
    var alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
    var clean = String(text || "").toUpperCase().replace(/[\s=\-]/g, "");
    if (!clean || /[^A-Z2-7]/.test(clean)) return null;
    var bits = "";
    for (var i = 0; i < clean.length; i++) {
      var value = alphabet.indexOf(clean.charAt(i));
      if (value < 0) return null;
      bits += value.toString(2).padStart(5, "0");
    }
    var bytes = [];
    for (var j = 0; j + 8 <= bits.length; j += 8) bytes.push(parseInt(bits.slice(j, j + 8), 2));
    return new Uint8Array(bytes);
  }

  // 返回 {secret, label}，解析不了返回 null；base32 合法性由 validSecret 单独校验。
  function parseInput(text) {
    var raw = String(text || "").trim();
    if (!raw) return null;
    if (raw.indexOf("otpauth://") === 0) {
      try {
        var url = new URL(raw);
        var value = (url.searchParams.get("secret") || "").replace(/[\s\-]/g, "").toUpperCase();
        var issuer = url.searchParams.get("issuer") || "";
        var path = decodeURIComponent(url.pathname.replace(/^\/totp\//, "")) || "";
        var name = issuer && path ? issuer + " · " + path : issuer || path;
        if (!value) return null;
        return { secret: value, label: name };
      } catch (err) {
        return null;
      }
    }
    return { secret: raw.replace(/[\s\-]/g, "").toUpperCase(), label: "" };
  }

  function validSecret(value) {
    var key = base32Decode(value);
    return !!(key && key.length >= 10);
  }

  async function totp(key, counter) {
    var buffer = new ArrayBuffer(8);
    var view = new DataView(buffer);
    view.setUint32(0, Math.floor(counter / 4294967296));
    view.setUint32(4, counter >>> 0);
    var cryptoKey = await crypto.subtle.importKey(
      "raw",
      key,
      { name: "HMAC", hash: "SHA-1" },
      false,
      ["sign"],
    );
    var signature = new Uint8Array(await crypto.subtle.sign("HMAC", cryptoKey, buffer));
    var offset = signature[signature.length - 1] & 0x0f;
    var value =
      ((signature[offset] & 0x7f) << 24) |
      (signature[offset + 1] << 16) |
      (signature[offset + 2] << 8) |
      signature[offset + 3];
    return String(value % Math.pow(10, DIGITS)).padStart(DIGITS, "0");
  }

  function fmt(code) {
    return code.slice(0, 3) + " " + code.slice(3);
  }

  function readSlot(keys) {
    try {
      return {
        secret: localStorage.getItem(keys[0]) || "",
        label: localStorage.getItem(keys[1]) || "",
      };
    } catch (err) {
      return { secret: "", label: "" };
    }
  }

  // 写入失败（浏览器禁用存储）返回 false
  function writeSlot(keys, value) {
    try {
      if (value.secret) {
        localStorage.setItem(keys[0], value.secret);
        localStorage.setItem(keys[1], value.label || "");
      } else {
        localStorage.removeItem(keys[0]);
        localStorage.removeItem(keys[1]);
      }
      return true;
    } catch (err) {
      return false;
    }
  }

  // 读取附加账户列表；老版本只有一个（cbot.otp.extra），读到时自动迁移。
  function loadExtras() {
    var list = [];
    try {
      var raw = localStorage.getItem(K_EXTRAS);
      var arr = raw ? JSON.parse(raw) : null;
      if (Array.isArray(arr)) {
        for (var i = 0; i < arr.length; i++) {
          var item = arr[i];
          if (item && item.secret) {
            list.push({ secret: String(item.secret).toUpperCase(), label: item.label || "" });
          }
        }
      }
    } catch (err) {
      list = [];
    }
    if (!list.length) {
      var old = readSlot(K_EXTRA_OLD);
      if (old.secret) list.push({ secret: old.secret.toUpperCase(), label: old.label || "" });
    }
    return list.slice(0, MAX_EXTRAS);
  }

  function saveExtras() {
    try {
      var plain = [];
      for (var i = 0; i < extras.length; i++) {
        plain.push({ label: extras[i].label || "", secret: extras[i].secret });
      }
      localStorage.setItem(K_EXTRAS, JSON.stringify(plain));
      localStorage.removeItem(K_EXTRA_OLD[0]);
      localStorage.removeItem(K_EXTRA_OLD[1]);
      return true;
    } catch (err) {
      return false;
    }
  }

  function showPairing() {
    pair.hidden = false;
    codeBox.hidden = true;
    reset.hidden = true;
    status.textContent = "未绑定";
    input.focus();
  }

  function showMainCode() {
    pair.hidden = true;
    codeBox.hidden = false;
    reset.hidden = false;
    account.textContent = main.label || "ciallo-bot";
    status.textContent = "已绑定 · 每 30 秒刷新";
  }

  function copyText(text, onDone) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        function () { onDone("已复制"); },
        function () { onDone("复制失败，长按选择"); },
      );
      return;
    }
    onDone("复制失败，长按选择");
  }

  function buildCard(item, index) {
    var card = document.createElement("section");
    card.className = "card";

    var label = document.createElement("p");
    label.className = "label";
    label.textContent = item.label || "账户 " + (index + 1);

    var code = document.createElement("div");
    code.className = "code";
    code.setAttribute("aria-live", "polite");
    code.textContent = "000 000";

    var barWrap = document.createElement("div");
    barWrap.className = "bar";
    var fill = document.createElement("span");
    fill.className = "bar-fill";
    barWrap.appendChild(fill);

    var row = document.createElement("div");
    row.className = "row";
    var left = document.createElement("span");
    left.className = "muted";
    left.textContent = "30 秒后刷新";
    var acts = document.createElement("span");
    acts.className = "row-actions";

    var copy = document.createElement("button");
    copy.type = "button";
    copy.className = "ghost small";
    copy.textContent = "复制";
    copy.addEventListener("click", function () {
      copyText(code.textContent.replace(/\s/g, ""), function (msg) {
        left.textContent = msg;
        setTimeout(function () { left.textContent = "30 秒后刷新"; }, 1500);
      });
    });

    var remove = document.createElement("button");
    remove.type = "button";
    remove.className = "ghost small";
    remove.textContent = "移除";
    remove.addEventListener("click", function () {
      if (!confirm("移除\u300c" + (item.label || "账户 " + (index + 1)) + "\u300d？密钥会从这台设备删掉。")) return;
      var at = extras.indexOf(item);
      if (at >= 0) extras.splice(at, 1);
      saveExtras();
      renderExtras();
    });

    acts.appendChild(copy);
    acts.appendChild(remove);
    row.appendChild(left);
    row.appendChild(acts);

    var hint = document.createElement("p");
    hint.className = "hint";
    hint.textContent = "附加账户，和 ciallo-bot 登录无关。";

    card.appendChild(label);
    card.appendChild(code);
    card.appendChild(barWrap);
    card.appendChild(row);
    card.appendChild(hint);

    item.node = { card: card, code: code, fill: fill, left: left };
    return card;
  }

  function renderExtras() {
    while (extraList.firstChild) extraList.removeChild(extraList.firstChild);
    for (var i = 0; i < extras.length; i++) {
      extraList.appendChild(buildCard(extras[i], i));
    }
    extraAdd.textContent = extras.length ? "＋ 添加动态码" : "＋ 添加动态码";
    extraAdd.hidden = false;
  }

  async function paint(secret, target, counter) {
    try {
      var key = base32Decode(secret);
      if (!key) throw new Error("bad secret");
      target.textContent = fmt(await totp(key, counter));
    } catch (err) {
      target.textContent = "—— ——";
    }
  }

  async function tick() {
    var now = Date.now();
    var counter = Math.floor(now / 1000 / PERIOD);
    var used = (now / 1000) % PERIOD;
    var scale = Math.max(0, 1 - used / PERIOD).toFixed(3);
    var left = Math.ceil(PERIOD - used) + " 秒后刷新";

    if (main.secret) {
      bar.style.transform = "scaleX(" + scale + ")";
      remain.textContent = left;
      if (counter !== mainCounter) {
        mainCounter = counter;
        await paint(main.secret, digits, counter);
      }
    }

    for (var i = 0; i < extras.length; i++) {
      var item = extras[i];
      if (!item.node) continue;
      item.node.fill.style.transform = "scaleX(" + scale + ")";
      if (item.counter !== counter) {
        item.counter = counter;
        await paint(item.secret, item.node.code, counter);
      }
    }
  }

  function addExtra(parsed, label) {
    var secret = parsed.secret;
    for (var i = 0; i < extras.length; i++) {
      if (extras[i].secret === secret) return "dup";
    }
    if (extras.length >= MAX_EXTRAS) return "full";
    extras.push({
      secret: secret,
      label: label || parsed.label || "账户 " + (extras.length + 1),
    });
    return saveExtras() ? "ok" : "storage";
  }

  document.getElementById("pair-save").addEventListener("click", function () {
    var parsed = parseInput(input.value);
    error.textContent = "";
    if (!parsed || parsed.secret.length < 16) {
      error.textContent = "密钥至少要 16 位 Base32 字符。";
      return;
    }
    if (!validSecret(parsed.secret)) {
      error.textContent = "这不像一个 Base32 密钥，检查一下有没有抄错。";
      return;
    }
    main = { secret: parsed.secret, label: parsed.label };
    if (!writeSlot(K_MAIN, main)) {
      error.textContent = "浏览器不允许本地存储，无法保存密钥。";
      main = { secret: "", label: "" };
      return;
    }
    input.value = "";
    mainCounter = -1;
    showMainCode();
    tick();
  });

  document.getElementById("copy").addEventListener("click", function () {
    copyText(digits.textContent.replace(/\s/g, ""), function (msg) {
      status.textContent = msg;
      setTimeout(function () {
        status.textContent = main.secret ? "已绑定 · 每 30 秒刷新" : "未绑定";
      }, 1500);
    });
  });

  function clearMain() {
    if (!confirm("清空当前密钥并重新绑定？")) return;
    main = { secret: "", label: "" };
    mainCounter = -1;
    writeSlot(K_MAIN, main);
    input.value = "";
    error.textContent = "";
    showPairing();
  }

  reset.addEventListener("click", clearMain);
  document.getElementById("settings").addEventListener("click", clearMain);

  function bindExtra() {
    var text = prompt("粘贴 otpauth:// 链接或 Base32 密钥：");
    if (text === null) return;
    var parsed = parseInput(text);
    if (!parsed || !validSecret(parsed.secret)) {
      alert("这不像一个 Base32 密钥，检查一下有没有抄错。");
      return;
    }
    var label = parsed.label;
    if (!label) {
      label = prompt("给这个动态码起个名字（可留空）：", "账户 " + (extras.length + 1));
      if (label === null) label = "";
    }
    var result = addExtra(parsed, label);
    if (result === "dup") return alert("这个密钥已经加过了。");
    if (result === "full") return alert("最多 " + MAX_EXTRAS + " 个附加账户。");
    if (result === "storage") return alert("浏览器不允许本地存储，无法保存。");
    renderExtras();
    tick();
  }

  extraAdd.addEventListener("click", bindExtra);

  // 服务器给的配对链接：/otp#secret=XXX（片段不会发到服务器，也不进日志）
  // 附加账户用 /otp#extra=XXX&extra_label=名字，可重复多次批量添加。
  function consumeHash() {
    var hash = location.hash.replace(/^#/, "");
    if (!hash) return false;
    var params = new URLSearchParams(hash);
    var changed = false;

    var mainValue = params.get("secret") || params.get("s") || "";
    if (mainValue) {
      var parsedMain = parseInput(mainValue);
      if (parsedMain && validSecret(parsedMain.secret)) {
        main = {
          secret: parsedMain.secret,
          label: params.get("label") || parsedMain.label,
        };
        if (writeSlot(K_MAIN, main)) changed = true;
      }
    }

    var extraValues = params.getAll("extra").concat(params.getAll("x"));
    var extraLabels = params.getAll("extra_label").concat(params.getAll("extraLabel"));
    for (var i = 0; i < extraValues.length; i++) {
      var parsedExtra = parseInput(extraValues[i]);
      if (!parsedExtra || !validSecret(parsedExtra.secret)) continue;
      var fallback = extraLabels[i] || (i === 0 ? params.get("label") || "" : "");
      var res = addExtra(parsedExtra, fallback || parsedExtra.label);
      if (res === "ok" || res === "dup") changed = true;
    }

    if (changed) history.replaceState(null, "", location.pathname);
    return changed;
  }

  (async function boot() {
    main = readSlot(K_MAIN);
    extras = loadExtras();
    consumeHash();
    if (main.secret) showMainCode();
    else showPairing();
    renderExtras();
    setInterval(tick, 200);
    tick();

    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/otp/sw.js", { scope: "/otp/" }).catch(function () {});
    }
  })();
})();
