// 插件配置面板：把插件自带的前端挂进 Shadow DOM，并提供保存配置的 SDK。
// 约定见 docs/plugin-panels.md：frontend/panel.json（声明式）或 panel.js（自定义）。
import { api } from "./api.js";
import { dialog, toast } from "./ui.js";

const BASE_CSS = `
:host { display: block; color: var(--text); font: 13px/1.7 var(--sans); }
* { box-sizing: border-box; }
.form { display: grid; gap: 14px; }
.field { display: grid; gap: 6px; }
.label { font-size: 11px; color: var(--muted); display: flex; align-items: center; gap: 8px; }
.help { font-size: 10px; color: var(--faint); line-height: 1.7; }
.unit { font-size: 10px; color: var(--faint); margin-left: 6px; }
input[type="text"], input[type="number"], select, textarea {
  width: 100%; background: var(--input); border: 1px solid var(--border); color: var(--text);
  border-radius: 8px; padding: 8px 11px; font: inherit;
}
input:focus, select:focus, textarea:focus {
  outline: none; border-color: var(--accent-border); box-shadow: 0 0 0 3px var(--accent-soft);
}
textarea { min-height: 92px; resize: vertical; font-family: var(--mono); font-size: 12px; }
textarea.plain { font-family: inherit; font-size: 13px; }
.row { display: flex; align-items: center; gap: 10px; }
.switch { display: flex; align-items: center; gap: 9px; font-size: 13px; }
.switch input { width: 16px; height: 16px; accent-color: var(--accent); }
.actions { display: flex; align-items: center; gap: 9px; margin-top: 6px; }
.btn {
  border: 1px solid var(--border); background: transparent; color: var(--text);
  border-radius: 8px; padding: 7px 14px; font-size: 12px; cursor: pointer;
}
.btn.primary { background: var(--accent); border-color: var(--accent); color: #12151a; font-weight: 600; }
.btn:disabled { opacity: .55; cursor: not-allowed; }
.status { font-size: 11px; color: var(--muted); margin-left: auto; }
.status.ok { color: var(--green); }
.status.err { color: var(--red); }
.htmlish { margin-bottom: 14px; }
`;

const escape = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );

function assetUrl(key, name) {
  return `/api/plugins/${encodeURIComponent(key)}/panel/asset/${name}?v=${Date.now()}`;
}

async function fetchText(key, name) {
  const response = await fetch(assetUrl(key, name), { credentials: "same-origin" });
  if (!response.ok) throw new Error(`读取 ${name} 失败（${response.status}）`);
  return response.text();
}

export async function openPluginPanel(plugin) {
  let meta;
  try {
    meta = await api(`plugins/${encodeURIComponent(plugin.key)}/panel`);
  } catch (error) {
    toast(error.message, true);
    return;
  }
  const view = dialog({
    title: meta.title || plugin.name,
    description: meta.description || plugin.description || "",
    body: '<div class="panel-host" style="max-height:58vh;overflow:auto"></div>',
    footer: '<button class="button" data-close>关闭</button>',
  });
  const host = view.body.querySelector(".panel-host");
  const shadow = host.attachShadow({ mode: "open" });
  const base = document.createElement("style");
  base.textContent = BASE_CSS;
  shadow.append(base);
  if (meta.css) {
    try {
      const extra = document.createElement("style");
      extra.textContent = await fetchText(plugin.key, "panel.css");
      shadow.append(extra);
    } catch (error) {
      toast(error.message, true);
    }
  }
  if (meta.html) {
    try {
      const wrap = document.createElement("div");
      wrap.className = "htmlish";
      wrap.innerHTML = await fetchText(plugin.key, "panel.html");
      shadow.append(wrap);
    } catch (error) {
      toast(error.message, true);
    }
  }

  let config = {};
  let sensitiveFields = [];
  let sensitivePaths = [];
  let version = null;
  const applyText = (result) => {
    const status = result.apply_status;
    if (status === "applied") return "已保存，已生效";
    if (status === "next") return "已保存，下一轮生效";
    if (status === "reload_required") return "已保存，需重载插件后生效";
    if (status === "restart_required") return "已保存，需重启服务后生效";
    if (status === "apply_failed") return "已保存，但插件应用失败";
    if (result.restart_required) return "已保存，需重启服务后生效";
    return result.warning ? "已保存（插件未应用）" : "已保存，插件已应用";
  };
  try {
    const settings = await api(`plugins/${encodeURIComponent(plugin.key)}/settings`);
    config = settings.values || {};
    sensitiveFields = settings.sensitive_fields || [];
    sensitivePaths = settings.sensitive_paths || [];
    if (settings.version !== undefined) version = settings.version;
  } catch (error) {
    toast(error.message, true);
  }

  const sdk = {
    key: plugin.key,
    meta,
    shadow,
    config,
    api,
    toast,
    close: view.close,
    async save(values) {
      const body = { values };
      if (version !== null) body.version = version;
      let result;
      try {
        result = await api(`plugins/${encodeURIComponent(plugin.key)}/settings`, {
          method: "POST",
          body,
        });
      } catch (error) {
        if (error.status === 409) {
          throw new Error("配置已被其他操作修改，已拒绝覆盖，请关闭面板刷新后重试");
        }
        throw error;
      }
      if (!result.ok) throw new Error(result.error || "保存失败");
      sdk.config = result.values || {};
      sensitiveFields = result.sensitive_fields || [];
      sensitivePaths = result.sensitive_paths || [];
      if (result.version !== undefined) version = result.version;
      if (result.warning) toast(result.warning, true);
      else toast(applyText(result));
      return result;
    },
  };

  if (meta.json && meta.fields.length) {
    const form = renderForm(meta.fields, config, sdk, sensitiveFields, sensitivePaths);
    form._refreshSensitive = () => {
      form._sensitive = new Set(sensitiveFields);
      form._nestedSensitive = new Set(
        sensitivePaths
          .filter((path) => path.includes("."))
          .map((path) => path.split(".")[0]),
      );
      form._fill();
    };
    shadow.append(form);
  }
  if (meta.js) {
    try {
      const module = await import(assetUrl(plugin.key, "panel.js"));
      await module.default(shadow, sdk);
    } catch (error) {
      const box = document.createElement("p");
      box.className = "status err";
      box.textContent = `面板脚本加载失败：${error.message}`;
      shadow.append(box);
    }
  }
  if (!meta.json && !meta.js && meta.html) {
    const note = document.createElement("p");
    note.className = "status";
    note.textContent = "这个面板只提供静态说明，没有可保存的配置。";
    shadow.append(note);
  }
}

function renderForm(fields, config, sdk, sensitiveFields = [], sensitivePaths = []) {
  const form = document.createElement("form");
  form.className = "form";
  form.innerHTML = fields.map((field) => fieldHtml(field, config[field.key])).join("") +
    '<div class="actions"><button type="button" class="btn primary" data-save>保存</button><button type="button" class="btn" data-reset>重置</button><span class="status" data-status></span></div>';
  const status = form.querySelector("[data-status]");

  form._sensitive = new Set(sensitiveFields);
  form._nestedSensitive = new Set(
    sensitivePaths.filter((path) => path.includes(".")).map((path) => path.split(".")[0]),
  );
  const collect = () => {
    const values = {};
    fields.forEach((field) => {
      const input = form.querySelector(`[name="${field.key}"]`);
      if (!input) return;
      if (form._nestedSensitive.has(field.key)) return;
      if (form._sensitive.has(field.key) && !String(input.value || "").trim()) return;
      if (field.type === "bool") values[field.key] = input.checked;
      else if (field.type === "number") {
        const number = Number(input.value);
        if (!Number.isFinite(number)) throw new Error(`${field.label || field.key} 不是数字`);
        values[field.key] = number;
      } else if (field.type === "lines") {
        values[field.key] = input.value
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean);
      } else values[field.key] = input.value;
    });
    return values;
  };

  const fill = () => {
    fields.forEach((field) => {
      const input = form.querySelector(`[name="${field.key}"]`);
      if (!input) return;
      const value = sdk.config[field.key];
      if (form._nestedSensitive.has(field.key)) {
        input.disabled = true;
        input.value = "含受保护字段，请用配置文件或专用面板编辑";
        return;
      }
      if (form._sensitive.has(field.key)) {
        input.value = "";
        input.type = "password";
        input.placeholder = "已隐藏；留空表示不修改";
        return;
      }
      if (field.type === "bool") input.checked = Boolean(value);
      else if (field.type === "lines") input.value = Array.isArray(value) ? value.join("\n") : value || "";
      else input.value = value === undefined || value === null ? "" : value;
    });
  };
  form._fill = fill;

  form.querySelector("[data-save]").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    status.className = "status";
    status.textContent = "保存中…";
    button.disabled = true;
    try {
      const result = await sdk.save(collect());
      if (form._refreshSensitive) form._refreshSensitive();
      fill();
      status.className = result.apply_status === "apply_failed" ? "status err" : "status ok";
      status.textContent = applyText(result);
      window.dispatchEvent(new Event("console-refresh"));
    } catch (error) {
      status.className = "status err";
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  form.querySelector("[data-reset]").addEventListener("click", () => {
    sdk.config = sdk.config || {};
    fill();
    status.className = "status";
    status.textContent = "已回到打开时的值";
  });
  // Enter 不提交整页
  form.addEventListener("submit", (event) => event.preventDefault());
  fill();
  return form;
}

function fieldHtml(field, value) {
  const label = escape(field.label || field.key);
  const help = field.help ? `<div class="help">${escape(field.help)}</div>` : "";
  const unit = field.unit ? `<span class="unit">${escape(field.unit)}</span>` : "";
  const type = field.type || "text";
  if (type === "bool") {
    return `<label class="field"><span class="label">${label}</span><span class="switch"><input type="checkbox" name="${escape(field.key)}">${escape(field.on_text || "启用")}</span>${help}</label>`;
  }
  if (type === "select") {
    const options = (field.options || [])
      .map((item) => {
        const pair = Array.isArray(item) ? item : [item, item];
        return `<option value="${escape(pair[0])}">${escape(pair[1])}</option>`;
      })
      .join("");
    return `<label class="field"><span class="label">${label}${unit}</span><select name="${escape(field.key)}">${options}</select>${help}</label>`;
  }
  if (type === "lines" || type === "textarea") {
    const cls = type === "lines" ? "" : ' class="plain"';
    return `<label class="field"><span class="label">${label}</span><textarea name="${escape(field.key)}"${cls} placeholder="${escape(field.placeholder || "")}"></textarea>${help}</label>`;
  }
  if (type === "number") {
    const attrs = ["min", "max", "step"]
      .filter((key) => field[key] !== undefined)
      .map((key) => `${key}="${escape(field[key])}"`)
      .join(" ");
    return `<label class="field"><span class="label">${label}${unit}</span><input type="number" name="${escape(field.key)}" ${attrs}>${help}</label>`;
  }
  return `<label class="field"><span class="label">${label}</span><input type="text" name="${escape(field.key)}" placeholder="${escape(field.placeholder || "")}">${help}</label>`;
}
