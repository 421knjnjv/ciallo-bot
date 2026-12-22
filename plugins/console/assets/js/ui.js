import { icon } from "./icons.js";

export const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );

export function badge(label, tone = "", dot = false) {
  return `<span class="badge ${tone}">${dot ? '<span class="status-dot"></span>' : ""}${esc(label)}</span>`;
}

export function heading(title, description, actions = "", eyebrow = "WORKSPACE") {
  return `<div class="page-heading"><div><div class="page-eyebrow">${esc(eyebrow)}</div><h1>${esc(title)}</h1><p class="page-subtitle">${esc(description)}</p></div><div class="heading-actions">${actions}</div></div>`;
}

export function metric(label, value, unit, detail, kind) {
  return `<div class="metric"><span class="metric-icon">${icon(kind)}</span><p class="metric-label">${esc(label)}</p><div class="metric-value">${esc(value)}<small>${esc(unit)}</small></div><p class="metric-detail">${esc(detail)}</p></div>`;
}

export function empty(title, description, kind = "box") {
  return `<div class="empty-state"><div class="empty-illustration">${icon(kind)}</div><h2>${esc(title)}</h2><p>${esc(description)}</p></div>`;
}

export function toast(message, error = false) {
  const item = document.createElement("div");
  item.className = "toast" + (error ? " error" : "");
  item.setAttribute("role", error ? "alert" : "status");
  item.innerHTML = icon(error ? "alert" : "circlecheck") + `<span>${esc(message)}</span>`;
  document.getElementById("toasts").append(item);
  setTimeout(() => item.remove(), 5000);
}

export async function action(button, work) {
  const errorBox = button?.closest("dialog")?.querySelector(".form-error");
  if (errorBox) errorBox.textContent = "";
  const html = button?.innerHTML;
  if (button) {
    button.disabled = true;
    button.innerHTML = '<span class="spinner"></span>';
  }
  try {
    return await work();
  } catch (error) {
    if (errorBox?.isConnected) errorBox.textContent = error.message;
    else toast(error.message, true);
  } finally {
    if (button?.isConnected) {
      button.disabled = false;
      button.innerHTML = html;
    }
  }
}

export function dialog({ title, description = "", body = "", footer = "", onClose, className = "" }) {
  const element = document.createElement("dialog");
  element.className = "dialog " + className;
  element.innerHTML = `<div class="dialog-header"><div><h2>${esc(title)}</h2><p>${esc(description)}</p></div><button type="button" class="icon-button" data-close aria-label="关闭">${icon("x")}</button></div><div class="dialog-body">${body}</div><div class="dialog-footer">${footer || '<button class="button" data-close>关闭</button>'}</div>`;
  document.getElementById("dialogs").append(element);
  element.showModal();
  const close = () => element.close();
  element.querySelectorAll("[data-close]").forEach((button) => (button.onclick = close));
  element.addEventListener("click", (event) => {
    if (event.target === element) close();
  });
  element.addEventListener(
    "close",
    () => {
      onClose?.();
      element.remove();
    },
    { once: true },
  );
  return {
    element,
    body: element.querySelector(".dialog-body"),
    footer: element.querySelector(".dialog-footer"),
    close,
  };
}

export function fmtUptime(seconds) {
  const total = Math.max(0, Math.floor(seconds || 0));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (days) return `${days} 天 ${hours} 小时`;
  if (hours) return `${hours} 小时 ${minutes} 分`;
  return `${minutes} 分钟`;
}

export function fmtTime(seconds) {
  if (!seconds) return "—";
  return new Date(seconds * 1000).toLocaleString();
}

export async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制到剪贴板");
  } catch {
    toast("复制失败，请手动选择复制。", true);
  }
}
