import { api } from "./api.js";
import { mountIcons, icon } from "./icons.js";
import { toast } from "./ui.js";
import {
  renderDiary,
  renderElevate,
  renderGroups,
  renderJargon,
  renderMemes,
  renderNames,
  renderReplies,
  renderLogs,
  renderMemory,
  renderPlugins,
  renderSafety,
  renderStatus,
} from "./views.js";

try {
  document.documentElement.dataset.theme =
    localStorage.getItem("cbot-theme") || document.documentElement.dataset.theme || "dark";
} catch (error) {}

const ROUTES = {
  status: ["状态", renderStatus],
  groups: ["群聊", renderGroups],
  plugins: ["插件", renderPlugins],
  memory: ["记忆", renderMemory],
  diary: ["日记", renderDiary],
  memes: ["表情", renderMemes],
  replies: ["回复", renderReplies],
  names: ["称呼", renderNames],
  jargon: ["词库", renderJargon],
  safety: ["敏感词", renderSafety],
  logs: ["日志", renderLogs],
  elevate: ["提权", renderElevate],
};

const root = document.getElementById("content");
let overview = null;
let rendering = false;
let pendingRender = false;
let renderedKey = "";
let polling = false;

function route() {
  const key = location.hash.slice(1);
  return Object.hasOwn(ROUTES, key) ? key : "status";
}

function paintNav() {
  const key = route();
  document.querySelectorAll("[data-route]").forEach((link) =>
    link.classList.toggle("active", link.dataset.route === key),
  );
  document.getElementById("breadcrumb-current").textContent = ROUTES[key][0];
  document.title = `${ROUTES[key][0]} · ciallo-bot`;
}

function paintCounts() {
  if (!overview) return;
  document.getElementById("nav-plugin-count").textContent = overview.plugins.length;
  document.getElementById("nav-memory-count").textContent = overview.memory.total;
  document.getElementById("nav-safety-count").textContent = overview.safety.words;
  document.getElementById("instance-state").textContent = "实例运行中";
  document.getElementById("instance-sub").textContent =
    `${overview.app.name} · ${overview.plugins.length} 插件`;
  document.getElementById("instance-dot").className = "status-dot good";
  document.getElementById("local-status").innerHTML = '<span class="status-dot good"></span>本地运行';
  hideBanner();
}

function offline() {
  document.getElementById("instance-state").textContent = "连接中断";
  document.getElementById("instance-dot").className = "status-dot warn";
  document.getElementById("local-status").innerHTML = '<span class="status-dot warn"></span>重连中';
  showBanner();
}

/* 断线提示：不替换内容，只在顶部挂一条，恢复后自动消失。
   隧道抖动时体验差别很大——页面不会变成报错页，也不需要手动刷新。 */
let bannerTimer = null;
function showBanner() {
  let banner = document.getElementById("conn-banner");
  if (!banner) {
    banner = document.createElement("div");
    banner.id = "conn-banner";
    banner.className = "conn-banner";
    banner.innerHTML = `${icon("alert")}<span>连接中断，正在自动重试…</span><button class="button small" data-retry>立刻重试</button>`;
    document.querySelector(".main-shell").prepend(banner);
    banner.querySelector("[data-retry]").addEventListener("click", () => {
      banner.remove();
      render(true);
    });
  }
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(() => banner && banner.remove(), 60000);
}
function hideBanner() {
  document.getElementById("conn-banner")?.remove();
}

async function loadOverview() {
  overview = await api("overview");
  paintCounts();
  return overview;
}

function fatal(error) {
  root.innerHTML = `<div class="empty-state"><div class="empty-illustration">${icon("alert")}</div><h2>连不上控制台</h2><p>${error.message}<br>如果走的是 SSH 隧道，确认隧道还在；页面会自动重试。</p><button class="button primary" data-reload>重新加载</button></div>`;
  root.querySelector("[data-reload]")?.addEventListener("click", () => location.reload());
}

async function render(force = false) {
  if (rendering) {
    pendingRender = true;
    return;
  }
  rendering = true;
  const key = route();
  paintNav();
  closeSidebar();
  try {
    if (!overview || force) await loadOverview();
    await ROUTES[key][1](root, overview);
    mountIcons(root);
    renderedKey = key;
    hideBanner();
  } catch (error) {
    if (error.status === 429) {
      // 被限流：页面内容还在，过一会儿再说，不要显示断线
      toast("请求太频繁被限流，稍后自动重试", true);
    } else {
      offline();
      if (!renderedKey) fatal(error);
      else toast(error.message, true);
    }
  } finally {
    rendering = false;
    if (pendingRender || renderedKey !== route()) {
      pendingRender = false;
      render();
    }
  }
}

/* ---------------------------------------------------------------- 交互 */
function closeSidebar() {
  document.getElementById("sidebar").classList.remove("open");
  document.getElementById("sidebar-shade").classList.remove("open");
}

document.getElementById("mobile-menu").addEventListener("click", () => {
  document.getElementById("sidebar").classList.add("open");
  document.getElementById("sidebar-shade").classList.add("open");
});
document.getElementById("sidebar-shade").addEventListener("click", closeSidebar);
window.addEventListener("hashchange", () => {
  window.scrollTo({ top: 0 });
  render();
});

document.getElementById("refresh-button").addEventListener("click", async () => {
  try {
    await render(true);
    toast("已刷新");
  } catch (error) {
    toast(error.message, true);
  }
});

window.addEventListener("console-refresh", () => render(true));
window.addEventListener("online", () => render(true));

/* ---------------------------------------------------------------- 主题 */
const themeButton = document.getElementById("theme-toggle");
function paintTheme() {
  const theme = document.documentElement.dataset.theme || "dark";
  themeButton.innerHTML = icon(theme === "dark" ? "moon" : "sun");
  themeButton.setAttribute("title", theme === "dark" ? "切换到亮色" : "切换到暗色");
}
themeButton.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem("cbot-theme", next);
  } catch (error) {}
  paintTheme();
});
paintTheme();

/* ---------------------------------------------------------------- 轮询 */
setInterval(async () => {
  if (document.hidden || polling || rendering) return;
  polling = true;
  try {
    await loadOverview();
    const key = route();
    if (key === "status" || key === "plugins") {
      await ROUTES[key][1](root, overview);
      mountIcons(root);
      renderedKey = key;
    }
    hideBanner();
  } catch (error) {
    if (error.status !== 429) offline();
  } finally {
    polling = false;
  }
}, 20000);

mountIcons();
render();
