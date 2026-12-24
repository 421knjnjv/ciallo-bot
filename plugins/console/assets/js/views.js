import { api } from "./api.js";
import { icon } from "./icons.js";
import { openPluginPanel } from "./panel.js";
import {
  action,
  badge,
  copy,
  dialog,
  empty,
  esc,
  fmtTime,
  fmtUptime,
  heading,
  metric,
  toast,
} from "./ui.js";

const COLORS = { L1: "accent", L2: "green", DL1: "violet", DL2: "warn", DL3: "neutral" };

/* 状态页只需要最近几行日志：45 秒内复用，失败也不让整页挂掉。 */
let logsCache = { at: 0, data: null };
async function recentLogs() {
  if (logsCache.data && Date.now() - logsCache.at < 45000) return logsCache.data;
  try {
    const data = await api("logs?n=8");
    logsCache = { at: Date.now(), data };
    return data;
  } catch (error) {
    return {
      lines: [],
      error:
        error.status === 429
          ? "日志接口被限流，稍后自动恢复"
          : `日志暂时不可用：${error.message}`,
    };
  }
}

/* ------------------------------------------------------------------ 状态 */
export async function renderStatus(root, overview) {
  const app = overview.app;
  const memory = overview.memory;
  root.innerHTML = heading(
    "运行状态",
    "实例、插件与调度任务的一次快照。数据每 15 秒自动刷新。",
    '<button class="button" data-refresh>刷新</button>',
    "OVERVIEW",
  );
  const metrics = document.createElement("div");
  metrics.className = "metrics";
  metrics.innerHTML = [
    metric("运行时长", fmtUptime(app.uptime), "", `启动于 ${fmtTime(app.started_at)}`, "clock"),
    metric("插件", String(overview.plugins.length), "个", "全部已加载", "puzzle"),
    metric("命令", String(overview.commands.length), "条", "可在群里直接触发", "terminal"),
    metric("记忆", String(memory.total), "条", `${memory.backend} 后端 · 待整理 ${memory.pending}`, "brain"),
  ].join("");
  root.append(metrics);

  const persona = document.createElement("section");
  persona.className = "group-section";
  persona.innerHTML = `<h2>人格卡</h2><p data-persona-status></p>
    <button class="button" data-persona="validate">校验</button>
    <button class="button" data-persona="preview">预览</button>
    <button class="button" data-persona="reload">安全重载</button>
    <p data-persona-result role="status"></p>`;
  root.append(persona);
  const showPersona = (data) => {
    persona.querySelector("[data-persona-status]").textContent = data.status === "loaded"
      ? `${data.name} · ${data.format} · ${data.version} · 已加载`
      : "未加载";
  };
  const result = persona.querySelector("[data-persona-result]");
  api("persona").then(showPersona).catch((error) => { result.textContent = error.message; });
  for (const button of persona.querySelectorAll("[data-persona]")) {
    button.addEventListener("click", async () => {
      const operation = button.dataset.persona;
      button.disabled = true;
      try {
        const data = await api("persona/" + operation, { method: "POST", body: {} });
        const view = data.preview;
        if (operation === "reload") showPersona(data);
        result.textContent = view
          ? `${view.names.join("、")} · 自称 ${view.self_reference || "—"} · 主人称呼 ${view.owner_title} · 示例 ${view.examples} 组`
          : operation === "reload" ? "已重载" : "校验通过";
        if (data.warnings.length) result.textContent += " · " + data.warnings.join("、");
      } catch (error) {
        result.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  }

  const notes = [];
  if (memory.error) {
    notes.push(
      `<div class="notice error">${icon("alert")}<div><strong>记忆整理报错：</strong>${esc(memory.error)}</div></div>`,
    );
  }
  if (notes.length) {
    const box = document.createElement("div");
    box.style.display = "grid";
    box.style.gap = "10px";
    box.style.marginBottom = "24px";
    box.innerHTML = notes.join("");
    root.append(box);
  }

  const section = document.createElement("section");
  section.className = "group-section";
  section.innerHTML = `<div class="group-heading"><strong>插件</strong><span class="count">${overview.plugins.length}</span><span class="group-line"></span></div>`;
  const grid = document.createElement("div");
  grid.className = "card-grid";
  grid.innerHTML = overview.plugins
    .map(
      (plugin) => `<div class="card"><div class="card-header"><span class="card-icon">${icon("puzzle")}</span><div class="card-heading"><h3>${esc(plugin.name)} ${badge("v" + plugin.version, "accent")}</h3><div class="card-id">${esc(plugin.key)}</div></div></div><p class="card-description">${esc(plugin.description || "没有写说明")}</p><div class="card-footer"><span>定时任务 ${plugin.jobs} 个</span></div></div>`,
    )
    .join("");
  section.append(grid);
  root.append(section);

  const diag = overview.diagnostics || { components: {}, issues: [] };
  const diagSection = document.createElement("section");
  diagSection.className = "group-section";
  const names = { entry: "入口", queue: "队列", model: "模型", storage: "存储", send: "发送", admin: "管理" };
  const tone = { ok: "green", warn: "warn", error: "error" };
  const issues = diag.issues || [];
  const detailOf = (key, view) => {
    if (key === "model") return `请求 ${view.requests || 0} · 失败 ${view.failed || 0} · 超时 ${view.timeouts || 0} · 未知用量 ${view.unknown_usage || 0}`;
    if (key === "queue") return `活跃 ${Object.values(view.lanes || {}).reduce((a, l) => a + (l.active || 0), 0)} · 排队 ${Object.values(view.lanes || {}).reduce((a, l) => a + (l.queued || 0), 0)}`;
    if (key === "storage") return `后端 ${view.backend || "none"} · 共 ${view.total || 0} 条 · 待整理 ${view.pending || 0}`;
    if (key === "send") return `发送 ${view.total || 0} · 确认率 ${Math.round((view.success_rate || 0) * 100)}%`;
    if (key === "entry") return `已加载 ${(view.plugins || {}).loaded_count || 0} 个插件`;
    if (key === "admin") return `配置 ${view.config_ok ? "正常" : "异常"} · 近期变更 ${(view.recent_config_changes || []).length}`;
    return "";
  };
  diagSection.innerHTML = `<div class="group-heading"><strong>诊断</strong><span class="count">${esc(diag.healthy ? "正常" : "异常")}</span><span class="group-line"></span></div>`
    + `<div class="card-grid">${Object.keys(names).map((key) => {
      const view = (diag.components || {})[key] || {};
      const status = view.status || "ok";
      const label = { ok: "正常", warn: "注意", error: "异常" }[status] || status;
      const detail = detailOf(key, view);
      return `<div class="card"><div class="card-header"><span class="card-icon ${tone[status] || "neutral"}">${icon("activity")}</span><div class="card-heading"><h3>${esc(names[key])} ${badge(label, tone[status] || "neutral")}</h3><div class="card-id">${esc(key)}</div></div></div>${detail ? `<p class="card-description">${esc(detail)}</p>` : ""}</div>`;
    }).join("")}</div>`
    + (issues.length
      ? `<div class="notice ${issues.some((i) => i.level === "error") ? "error" : "warn"}">${icon("alert")}<div><strong>诊断提示：</strong>${issues.map((i) => `<div>${esc(names[i.component] || i.component)}：${esc(i.reason)}</div>`).join("")}</div></div>`
      : "");
  root.append(diagSection);

  const usage = overview.usage || {};
  if (usage.available) {
    const usageSection = document.createElement("section");
    usageSection.className = "group-section";
    const kinds = Object.entries(usage.by_kind || {})
      .map(([kind, item]) => `<div>${esc(kind)}：${item.calls || 0} 次，入 ${(item.prompt || 0).toLocaleString()} / 出 ${(item.completion || 0).toLocaleString()}</div>`)
      .join("");
    usageSection.innerHTML = `<div class="group-heading"><strong>用量（最近 ${esc(usage.days || 7)} 天）</strong><span class="count">¥${(usage.cost || 0).toFixed(3)}</span><span class="group-line"></span></div>`
      + `<div class="card-grid">${[
        metric("调用", String(usage.calls || 0), "次", `输入 ${(usage.prompt || 0).toLocaleString()} / 输出 ${(usage.completion || 0).toLocaleString()}`, "activity"),
        metric("费用", `¥${(usage.cost || 0).toFixed(3)}`, "", `含搜索 ¥${(usage.search_cost || 0).toFixed(3)}`, "terminal"),
        metric("异常", String((usage.failed || 0) + (usage.unknown || 0)), "次", `失败 ${usage.failed || 0} · 未知用量 ${usage.unknown || 0}`, "alert"),
      ].join("")}</div>`
      + (kinds ? `<div class="notice">${icon("activity")}<div>${kinds}</div></div>` : "");
    root.append(usageSection);
  }

  const logsTitle = document.createElement("section");
  logsTitle.className = "group-section";
  logsTitle.innerHTML = `<div class="group-heading"><strong>最近日志</strong><span class="group-line"></span><a class="button small ghost" href="#logs">看全部</a></div>`;
  const logs = await recentLogs();
  const block = document.createElement("pre");
  block.className = "mono-block";
  block.innerHTML = logs.lines.length
    ? logs.lines.map((line) => `<span class="log-line"><span class="lv ${esc(line.level)}">${esc(line.level)}</span><span class="msg">${esc(line.text)}</span></span>`).join("")
    : '<span class="muted">（日志是空的）</span>';
  logsTitle.append(block);
  root.append(logsTitle);
  root.querySelector("[data-refresh]")?.addEventListener("click", () =>
    window.dispatchEvent(new Event("console-refresh")),
  );
}

/* ------------------------------------------------------------------ 插件 */
export async function renderPlugins(root, overview) {
  root.innerHTML = heading(
    "插件",
    "一个目录一个插件，加载顺序由依赖决定。任务数是该插件注册的定时任务。",
    "",
    "PLUGINS",
  );
  if (!overview.plugins.length) {
    root.innerHTML += empty("还没有插件", "plugins/ 下每个带 __init__.py 的目录都会被发现。", "puzzle");
    return;
  }
  const grid = document.createElement("div");
  grid.className = "card-grid";
  grid.innerHTML = overview.plugins
    .map(
      (plugin) => `<div class="card">
        <div class="card-header">
          <span class="card-icon ${plugin.jobs ? "green" : "neutral"}">${icon("puzzle")}</span>
          <div class="card-heading">
            <h3>${esc(plugin.name)}</h3>
            <div class="card-id">${esc(plugin.key)}</div>
          </div>
          ${badge("v" + (plugin.version || "0.1"), "accent")}
        </div>
        <p class="card-description">${esc(plugin.description || "没有写说明")}</p>
        <div class="card-footer">
          <span>${plugin.jobs ? `定时任务 ${plugin.jobs} 个` : "没有定时任务"}</span>
          <div class="actions">${
            plugin.panel
              ? `<button class="button small" data-panel="${esc(plugin.key)}">配置</button>`
              : ""
          }</div>
        </div>
      </div>`,
    )
    .join("");
  root.append(grid);
  grid.querySelectorAll("[data-panel]").forEach((button) => {
    button.addEventListener("click", () => {
      const plugin = overview.plugins.find((item) => item.key === button.dataset.panel);
      if (plugin) openPluginPanel(plugin);
    });
  });

  const section = document.createElement("section");
  section.className = "group-section";
  section.innerHTML = `<div class="group-heading"><strong>命令</strong><span class="count">${overview.commands.length}</span><span class="group-line"></span></div>`;
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  wrap.innerHTML = `<table><thead><tr><th style="width:200px">触发词</th><th>所属插件</th></tr></thead><tbody>${
    overview.commands.map((item) => `<tr><td class="mono">${esc(item.trigger)}</td><td>${esc(item.plugin || "—")}</td></tr>`).join("") ||
    '<tr><td colspan="2" class="muted">还没有注册命令</td></tr>'
  }</tbody></table>`;
  section.append(wrap);
  root.append(section);
}

/* ------------------------------------------------------------------ 记忆 */
export async function renderMemory(root) {
  const memory = await api("memory");
  root.innerHTML = heading(
    "记忆",
    "分层记忆的当前分布。L1 短期、L2 中期、DL 系列是整理后的长期层。",
    '<button class="button" data-refresh>刷新</button>',
    "MEMORY",
  );
  const metrics = document.createElement("div");
  metrics.className = "metrics";
  metrics.innerHTML = [
    metric("总计", String(memory.total), "条", `${memory.backend} 后端`, "database"),
    ...memory.stats.map((item) =>
      metric(
        item.layer,
        String(item.count),
        "条",
        item.chars ? `${Math.round(item.chars / 1000)}k 字` : "无字数统计",
        "layers",
      ),
    ),
  ].join("");
  root.append(metrics);

  if (memory.read_only) {
    root.insertAdjacentHTML(
      "beforeend",
      `<div class="notice warn" style="margin-bottom:20px">${icon("lock")}<div><strong>当前是只读模式。</strong>另一个进程占着写锁，本实例不会写库、也不会整理。</div></div>`,
    );
  }
  if (memory.error) {
    root.insertAdjacentHTML(
      "beforeend",
      `<div class="notice error" style="margin-bottom:20px">${icon("alert")}<div><strong>最近一次整理失败：</strong>${esc(memory.error)}</div></div>`,
    );
  }

  const pending = document.createElement("section");
  pending.className = "group-section";
  pending.innerHTML = `<div class="group-heading"><strong>待整理</strong><span class="count">${memory.pending.length}</span><span class="group-line"></span></div>`;
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  wrap.innerHTML = `<table><thead><tr><th>类型</th><th>会话</th><th style="width:110px">条数</th></tr></thead><tbody>${
    memory.pending.map((item) => `<tr><td>${esc(item.kind)}</td><td class="mono">${esc(item.key)}</td><td>${item.n}</td></tr>`).join("") ||
    '<tr><td colspan="3" class="muted">没有等待整理的批次</td></tr>'
  }</tbody></table>`;
  pending.append(wrap);
  root.append(pending);

  const text = document.createElement("section");
  text.className = "group-section";
  text.innerHTML = `<div class="group-heading"><strong>统计原文</strong><span class="group-line"></span></div>`;
  const block = document.createElement("pre");
  block.className = "mono-block";
  block.textContent = memory.text || "（没有统计信息）";
  text.append(block);
  root.append(text);
  root.querySelector("[data-refresh]")?.addEventListener("click", () =>
    window.dispatchEvent(new Event("console-refresh")),
  );
}

/* ------------------------------------------------------------------ 日记 */
export async function renderDiary(root) {
  root.innerHTML = heading(
    "日记",
    "选群或日期翻看已经写下的日记；日期留空就是最新一篇。",
    "",
    "DIARY",
  );
  const toolbar = document.createElement("div");
  toolbar.className = "section-toolbar";
  toolbar.innerHTML =
    '<div style="display:flex;gap:9px;flex-wrap:wrap;align-items:center">' +
      '<select class="input" id="diary-kind" style="width:110px">' +
        '<option value="private">私聊</option>' +
        '<option value="group">群聊</option>' +
      '</select>' +
      '<select class="input" id="diary-group" style="width:230px;display:none"></select>' +
      '<input class="input" id="diary-date" type="date" list="diary-dates" style="width:180px">' +
      '<datalist id="diary-dates"></datalist>' +
    '</div>' +
    '<div style="display:flex;gap:9px">' +
      '<button class="button" id="diary-latest">最新</button>' +
      '<button class="button primary" id="diary-load">查看</button>' +
    '</div>';
  root.append(toolbar);
  const block = document.createElement("pre");
  block.className = "mono-block";
  block.id = "diary-text";
  block.textContent = "加载中…";
  root.append(block);

  const kind = document.getElementById("diary-kind");
  const group = document.getElementById("diary-group");
  const date = document.getElementById("diary-date");
  const dates = document.getElementById("diary-dates");

  const fillDates = (list) => {
    dates.innerHTML = (list || []).map((day) => '<option value="' + esc(day) + '"></option>').join("");
    if (list && list.length) {
      date.min = list[0];
      date.max = list[list.length - 1];
    } else {
      date.removeAttribute("min");
      date.removeAttribute("max");
    }
  };

  const load = async () => {
    const current = kind.value;
    if (current === "group" && !group.value) {
      block.textContent = "没有可看的群日记";
      return;
    }
    block.textContent = "加载中…";
    try {
      const query =
        "diary?kind=" + encodeURIComponent(current) +
        "&group_id=" + encodeURIComponent(current === "group" ? group.value : "") +
        "&date=" + encodeURIComponent(date.value.trim());
      const data = await api(query);
      block.textContent = data.text || "（没有）";
      if (data.date) date.value = data.date;
      fillDates(data.dates || []);
    } catch (error) {
      block.textContent = error.message;
    }
  };

  const loadGroups = async () => {
    try {
      const data = await api("diary/groups");
      const items = data.groups || [];
      group.innerHTML = items.length
        ? items
            .map(
              (item) =>
                '<option value="' + esc(item.gid) + '">群 ' + esc(item.gid) +
                " · " + esc(item.latest || "无日记") + " · " + item.count + " 篇</option>",
            )
            .join("")
        : '<option value="">（没有群日记）</option>';
      group.disabled = !items.length;
    } catch (error) {
      group.innerHTML = '<option value="">（读取群列表失败）</option>';
    }
  };

  kind.addEventListener("change", () => {
    group.style.display = kind.value === "group" ? "" : "none";
    load();
  });
  date.addEventListener("change", load);
  document.getElementById("diary-latest").addEventListener("click", () => {
    date.value = "";
    load();
  });
  document.getElementById("diary-load").addEventListener("click", load);

  await loadGroups();
  if (kind.value === "group") group.style.display = "";
  await load();
}
/* ------------------------------------------------------------------ 群聊 */
export async function renderGroups(root) {
  root.innerHTML = heading(
    "群聊",
    "每个群单独控制是否接话和接话频率；改完立即生效。",
    "",
    "GROUPS",
  );
  const data = await api("groups");
  const groups = data.groups || [];
  if (!groups.length) {
    root.innerHTML += empty("还没有接管的群", "先在配置里加入群，机器人进群后这里会出现。", "user");
    return;
  }
  const wrap = document.createElement("div");
  wrap.className = "group-list";
  const rows = groups
    .map((group) => {
      const gid = esc(group.gid);
      const mode = group.mode || "normal";
      const freq = group.frequency || "medium";
      const name =
        group.name && group.name !== "群 " + group.gid ? esc(group.name) : "群 " + gid;
      const badge = group.active ? "" : '<span class="inactive-badge">未接管</span>';
      const options = [
        ["off", "关"],
        ["normal", "全开"],
        ["mention", "只回艾特"],
      ]
        .map((item) =>
          '<option value="' + item[0] + '"' + (mode === item[0] ? " selected" : "") + ">" + item[1] + "</option>",
        )
        .join("");
      const freqs = [
        ["low", "低"],
        ["medium", "中"],
        ["high", "高"],
        ["very_high", "很高"],
      ]
        .map((item) =>
          '<option value="' + item[0] + '"' + (freq === item[0] ? " selected" : "") + ">" + item[1] + "</option>",
        )
        .join("");
      return (
        '<div class="group-row" data-gid="' + gid + '" data-mode="' + mode + '" data-freq="' + freq + '">' +
        '<div class="group-name"><strong>' + name + '</strong>' +
        '<div class="group-id">' + gid + '</div>' + badge + "</div>" +
        '<div class="group-field"><label>状态</label>' +
        '<select class="input" data-mode>' + options + "</select></div>" +
        '<div class="group-field"><label>接话频率</label>' +
        '<select class="input" data-freq' + (mode === "normal" ? "" : " disabled") + ">" + freqs + "</select></div>" +
        '<div class="group-bili"><label><input type="checkbox" data-bili' +
        (group.bili_enabled ? " checked" : "") + '> B站解析</label><small class="muted"></small></div>' +
        "</div>"
      );
    })
    .join("");
  wrap.innerHTML = rows;
  root.append(wrap);

  const note = document.createElement("p");
  note.className = "muted";
  note.textContent =
    "关 = 观察模式，不回复但继续记录和学习；只回艾特 = 只回 @ 或叫名字；全开 = 按频率接话；未接管的群选全开会自动加入接管列表。开启 B站解析后，只回艾特模式也会自动解析链接。";
  root.append(note);

  wrap.querySelectorAll(".group-row[data-gid]").forEach((row) => {
    const modeSel = row.querySelector("[data-mode]");
    const freqSel = row.querySelector("[data-freq]");
    const gid = row.dataset.gid;
    const bili = row.querySelector("[data-bili]");
    const reason = row.querySelector(".group-bili small");
    let enabled = bili.checked;
    let active = !row.querySelector(".inactive-badge");
    const sync = (saving) => {
      modeSel.disabled = saving;
      freqSel.disabled = saving || modeSel.value !== "normal";
      reason.textContent = !active ? "未接管" : modeSel.value === "off" ? "群聊已关闭" : "";
      bili.disabled = saving || !!reason.textContent;
    };
    const save = async (event) => {
      const onlyBili = event.target === bili;
      sync(true);
      try {
        const result = await api("groups/" + encodeURIComponent(gid), {
          method: "POST",
          body: onlyBili ? { bili_enabled: bili.checked } : { mode: modeSel.value, frequency: freqSel.value },
        });
        active = result.active;
        enabled = result.group.bili_enabled;
        if (active) row.querySelector(".inactive-badge")?.remove();
        row.dataset.mode = active ? result.group.mode : "off";
        row.dataset.freq = result.group.frequency;
        toast("已保存，立即生效");
      } catch (error) {
        toast(error.message, true);
      } finally {
        bili.checked = enabled;
        modeSel.value = row.dataset.mode;
        freqSel.value = row.dataset.freq;
        sync(false);
      }
    };
    sync(false);
    for (const input of [modeSel, freqSel, bili]) input.addEventListener("change", save);
  });
}

/* ------------------------------------------------------------------ 回复记录 */
export async function renderReplies(root) {
  root.innerHTML = heading(
    "回复记录",
    "按窗口判断该不该接，再改用词；改前改后配对会存下来，后面当样例用。",
    "",
    "REPLIES",
  );
  const panel = document.createElement("section");
  panel.className = "reply-panel";
  root.append(panel);

  let status = "pending";
  let tag = "";

  const keepAreaVisible = (area) => {
    const vv = window.visualViewport;
    const rect = area.getBoundingClientRect();
    const visibleHeight = vv ? vv.height : window.innerHeight;
    const bottom = visibleHeight - 18;
    const top = 76;
    if (rect.bottom > bottom) {
      window.scrollBy({ top: rect.bottom - bottom, behavior: "smooth" });
    } else if (rect.top < top) {
      window.scrollBy({ top: rect.top - top, behavior: "smooth" });
    }
  };

  if (!window.__replyViewportBound) {
    window.__replyViewportBound = true;
    const vv = window.visualViewport;
    if (vv) {
      vv.addEventListener("resize", () => {
        const active = document.activeElement;
        if (active && active.classList.contains("reply-correction")) {
          setTimeout(() => keepAreaVisible(active), 80);
        }
      });
    }
  }

  const load = async () => {
    const data = await api("replies?status=" + status + "&limit=80" + (tag ? "&tag=" + encodeURIComponent(tag) : ""));
    const stats = data.stats || {};
    const items = data.items || [];
    const tab = (key, label) =>
      '<button class="button small ' + (status === key ? "primary" : "") +
      '" data-status="' + key + '">' + label + "</button>";
    panel.innerHTML =
      '<div class="reply-toolbar">' +
        '<div class="reply-tabs">' +
          tab("pending", "待判 " + (stats.pending || 0)) +
          tab("speak", "该接 " + (stats.speak || 0)) +
          tab("silent", "不该接 " + (stats.silent || 0)) +
          tab("wrong_target", "对象错 " + (stats.wrong_target || 0)) +
          tab("all", "全部 " + (stats.all || 0)) +
        "</div>" +
        '<select class="input" id="reply-tag-filter" style="width:150px">' +
          '<option value="">全部标签</option>' +
          ["过长", "越界", "抽象", "口头禅", "对象错", "两段"].map(
            (name) => '<option value="' + name + '"' + (tag === name ? " selected" : "") + ">" + name + "</option>",
          ).join("") +
        "</select>" +
        '<a class="button small" href="/api/replies/export">导出配对语料</a>' +
        '<span class="reply-metrics">两段 ' + (stats.two_para || 0) + " · 改写 " + (stats.rewrites || 0) + "</span>" +
        '<button class="button small" data-bulk-all>全选本页</button>' +
        '<button class="button small" data-bulk="speak">批量该接</button>' +
        '<button class="button small" data-bulk="silent">批量不该接</button>' +
        '<button class="button small" data-bulk="wrong_target">批量对象错</button>' +
      "</div>";
    panel.querySelector("#reply-tag-filter").addEventListener("change", async (event) => {
      tag = event.target.value;
      await load();
    });

    if (!items.length) {
      panel.innerHTML += empty("还没有待判的回复", "等机器人回几条，这里就会出现。", "book");
      return;
    }

    const list = document.createElement("div");
    list.className = "reply-list";
    list.innerHTML = items.map((item) => {
      const when = new Date((item.ts || 0) * 1000).toLocaleString("zh-CN", { hour12: false });
      const where = item.kind === "group" ? "群 " + item.session_key : "私聊 " + item.session_key;
      const trigger = item.trigger === "at" ? "点名" : (item.trigger === "batch" ? "连发" : "频率");
      const context = (item.context || []).slice(-6);
      const rows = context.map((row, index) => {
        const who = row.name || (row.role === "assistant" ? "机器人" : "群友");
        const inWindow = index >= context.length - 4;
        return '<div class="reply-msg ' + (row.role === "assistant" ? "bot " : "") +
          (inWindow ? "window" : "") + '">' +
          '<b>' + esc(who) + "</b><span>" + esc(row.text || "") + "</span></div>";
      }).join("");
      const decision = item.decision || "";
      const active = (value) => decision === value ? "primary" : "";
      const label = decision === "speak" ? "该接" : (decision === "silent" ? "不该接" : (decision === "wrong_target" ? "对象错" : "待判"));
      const approved = item.correction || (decision === "speak" ? item.reply : "");
      return '<article class="reply-card" data-id="' + esc(item.id) + '">' +
        '<div class="reply-head"><label class="reply-pick"><input type="checkbox" data-pick aria-label="选择"></label><span>' + esc(when) + " · " + esc(where) + " · " + trigger +
          ((item.tags || []).length ? " · " + item.tags.map((t) => '<span class="badge">' + esc(t) + "</span>").join(" ") : "") +
          "</span>" +
        '<span class="reply-status ' + (decision ? "ok" : "") + '">' + label + "</span></div>" +
        '<div class="reply-window-tip">窗口判定：最后 4 条</div>' +
        '<div class="reply-context">' + rows + "</div>" +
        '<div class="reply-target">' +
          '<div class="reply-target-head">' +
            '<div class="reply-target-label">本次要改的这句</div>' +
            '<button class="button small" data-copy-target>复制</button>' +
          "</div>" +
          '<div class="reply-target-text">' + esc(item.reply || "") + "</div>" +
        "</div>" +
        '<div class="reply-decision">' +
          '<button class="button small ' + active("speak") + '" data-decision="speak">该接</button>' +
          '<button class="button small ' + active("silent") + '" data-decision="silent">不该接</button>' +
          '<button class="button small ' + active("wrong_target") + '" data-decision="wrong_target">对象错</button>' +
        "</div>" +
        '<div class="reply-label-row">' +
          '<label class="reply-label">如果该接，应该怎么回</label>' +
          '<button class="button small" data-copy-correction>复制改写</button>' +
        "</div>" +
        '<textarea class="input reply-correction" rows="8" ' +
          (decision === "silent" || decision === "wrong_target" ? "disabled " : "") +
          'placeholder="不填就表示原句可以">' + esc(approved) + "</textarea>" +
        '<input class="input reply-note" placeholder="为什么改（可选，一句话）" value="' + esc(item.note || "") + '">' +
        '<label class="reply-public"><input type="checkbox" data-public' + (item.public ? " checked" : "") + '> 批准为跨群公共案例（脱敏）</label>' +
        '<select class="input reply-public-note" aria-label="公共案例原因">' +
          '<option value="">仅公开行为结论</option>' +
          '<option value="shorter">简短一点</option>' +
          '<option value="natural">简短自然</option>' +
          '<option value="stay_on_topic">围绕当前话题回答</option>' +
          '<option value="avoid_interrupting">避免打断他人对话</option>' +
          '<option value="avoid_repeating">避免重复已有内容</option>' +
          '<option value="avoid_guessing">不确定时不要猜测</option>' +
          '<option value="address_current_user">注意当前对话对象</option>' +
        '</select>' +
        '<div class="reply-actions"><button class="button small primary" data-save>保存判定</button>' +
        '<span class="reply-save-msg"></span></div></article>';
    }).join("");
    panel.append(list);

    const pickAll = panel.querySelector("[data-bulk-all]");
    if (pickAll) {
      pickAll.addEventListener("click", () => {
        const boxes = [...list.querySelectorAll("[data-pick]")];
        const turnOn = boxes.some((box) => !box.checked);
        boxes.forEach((box) => { box.checked = turnOn; });
      });
    }
    const bulk = async (decision) => {
      const ids = [...list.querySelectorAll("[data-pick]:checked")]
        .map((box) => box.closest(".reply-card").dataset.id)
        .filter(Boolean);
      if (!ids.length) {
        toast("先勾选要批量处理的条目", true);
        return;
      }
      const label = decision === "speak" ? "该接" : (decision === "silent" ? "不该接" : "对象错");
      if (!window.confirm("把选中的 " + ids.length + " 条标为「" + label + "」？")) return;
      try {
        await api("replies/bulk", {
          method: "POST",
          body: { ids, decision, note: "控制台批量" },
        });
        toast("已处理 " + ids.length + " 条");
        await load();
      } catch (error) {
        toast(error.message, true);
      }
    };
    panel.querySelectorAll("[data-bulk]").forEach((button) => {
      button.addEventListener("click", () => bulk(button.dataset.bulk));
    });

    panel.querySelectorAll("[data-status]").forEach((button) => {
      button.addEventListener("click", async () => {
        status = button.dataset.status;
        await load();
      });
    });

    list.querySelectorAll(".reply-card").forEach((card) => {
      const item = items.find((row) => row.id === card.dataset.id);
      let choice = item.decision || "";
      const area = card.querySelector(".reply-correction");
      area.addEventListener("focus", () => {
        setTimeout(() => {
          if (document.activeElement === area) {
            keepAreaVisible(area);
          }
        }, 280);
      });
      const copyText = async (text) => {
        try {
          if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(text);
            return;
          }
        } catch (error) {}
        const helper = document.createElement("textarea");
        helper.value = text;
        helper.style.position = "fixed";
        helper.style.opacity = "0";
        document.body.appendChild(helper);
        helper.select();
        document.execCommand("copy");
        helper.remove();
      };
      const flash = (button) => {
        const old = button.textContent;
        button.textContent = "已复制";
        setTimeout(() => { button.textContent = old; }, 1200);
      };
      card.querySelector("[data-copy-target]").addEventListener("click", async (event) => {
        await copyText(item.reply || "");
        flash(event.currentTarget);
      });
      card.querySelector("[data-copy-correction]").addEventListener("click", async (event) => {
        await copyText(area.value || "");
        flash(event.currentTarget);
      });
      card.querySelectorAll("[data-decision]").forEach((button) => {
        button.addEventListener("click", () => {
          choice = button.dataset.decision;
          card.querySelectorAll("[data-decision]").forEach((other) => {
            other.classList.toggle("primary", other.dataset.decision === choice);
          });
          area.disabled = choice === "silent" || choice === "wrong_target";
          if (choice === "speak" && !area.value.trim()) {
            area.value = item.reply || "";
          }
        });
      });
      card.querySelector("[data-save]").addEventListener("click", async () => {
        const msg = card.querySelector(".reply-save-msg");
        if (!choice) {
          msg.textContent = "先选该接 / 不该接 / 对象错";
          return;
        }
        try {
          await api("replies/revise", {
            method: "POST",
            body: {
              id: item.id,
              decision: choice,
              correction: choice === "speak" ? area.value : "",
              note: card.querySelector(".reply-note").value,
              public: card.querySelector("[data-public]").checked,
              public_note: card.querySelector(".reply-public-note").value,
            },
          });
          await load();
        } catch (error) {
          msg.textContent = error.message;
        }
      });
    });
  };

  await load();
}

/* ------------------------------------------------------------------ 表情 */
export async function renderMemes(root) {
  root.innerHTML = heading(
    "表情",
    "管理表情库：上传、打标签、删除；群里发表情包会优先从这里回。",
    "",
    "MEMES",
  );
  const data = await api("memes");
  const items = data.items || [];
  const upload = document.createElement("section");
  upload.className = "group-section";
  upload.innerHTML =
    '<div class="group-heading"><strong>上传表情</strong>' +
    '<span class="count">' + (data.total || 0) + " 张 / " +
    Object.keys(data.tags || {}).length + " 个标签</span></div>" +
    '<div class="meme-upload">' +
      '<input type="file" id="meme-file" accept="image/png,image/jpeg,image/gif,image/webp">' +
      '<input class="input" id="meme-tag" placeholder="标签，例如 开心">' +
      '<button class="button primary" id="meme-upload">上传</button>' +
    "</div>";
  root.append(upload);

  const file = document.getElementById("meme-file");
  const tag = document.getElementById("meme-tag");
  document.getElementById("meme-upload").addEventListener("click", () => {
    if (!file.files || !file.files[0]) {
      toast("先选一张图", true);
      return;
    }
    const chosen = file.files[0];
    if (chosen.size > 8 * 1024 * 1024) {
      toast("图片不能超过 8MB", true);
      return;
    }
    const label = (tag.value || "默认").trim();
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        await api("memes/add", {
          method: "POST",
          body: { data: String(reader.result), tag: label, tags: [label] },
        });
        toast("已上传");
        await renderMemes(root);
      } catch (error) {
        toast(error.message, true);
      }
    };
    reader.readAsDataURL(chosen);
  });

  if (!items.length) {
    root.innerHTML += empty("表情库是空的", "先上传一张图，或者用 /表情 存 在群里存图。", "message");
    return;
  }

  const grid = document.createElement("div");
  grid.className = "meme-grid";
  grid.innerHTML = items
    .map((item) => {
      const tags = (item.tags || []).join(" / ") || "无标签";
      const size = Math.max(1, Math.round((item.size || 0) / 1024));
      return (
        '<div class="meme-card">' +
        '<img src="/api/memes/asset?path=' + encodeURIComponent(item.id) + '" loading="lazy" alt="' + esc(item.name) + '">' +
        '<div class="meme-meta"><strong>' + esc(item.name) + "</strong><span>" + size + " KB</span></div>" +
        '<div class="meme-tags">' + esc(tags) + "</div>" +
        '<input class="input" data-tags value="' + esc((item.tags || []).join(" ")) + '" placeholder="标签，用空格分隔">' +
        '<div class="meme-actions">' +
          '<button class="button small" data-save>保存标签</button>' +
          '<button class="button small meme-del" data-del>删除</button>' +
        "</div></div>"
      );
    })
    .join("");
  root.append(grid);

  grid.querySelectorAll(".meme-card").forEach((card, index) => {
    const item = items[index];
    const tags = card.querySelector("[data-tags]");
    card.querySelector("[data-save]").addEventListener("click", async () => {
      const values = (tags.value || "").split(/[,\s，]+/).filter(Boolean);
      try {
        await api("memes/tags", {
          method: "POST",
          body: { id: item.id, tags: values },
        });
        toast("标签已保存");
        await renderMemes(root);
      } catch (error) {
        toast(error.message, true);
      }
    });
    card.querySelector("[data-del]").addEventListener("click", async () => {
      if (!confirm("删除这张表情？")) return;
      try {
        await api("memes/delete", { method: "POST", body: { id: item.id } });
        toast("已删除");
        await renderMemes(root);
      } catch (error) {
        toast(error.message, true);
      }
    });
  });
}

/* ------------------------------------------------------------------ 词库 */
export async function renderJargon(root) {
  const data = await api("jargon");
  const items = data.items || [];
  const groups = data.groups || [];
  const nameOf = (gid) => {
    const hit = groups.find((g) => g.gid === String(gid));
    return hit && hit.name ? hit.name : gid;
  };
  root.innerHTML = heading(
    "词库",
    "共 " + items.length + " 条。改释义、改别名、删误读都在每条右边；「合并重复」按词条名归一，权重相加。",
    '<input class="input" id="jargon-search" placeholder="搜词条或释义" style="width:180px">' +
      ' <button class="button" id="jargon-merge">合并重复</button>',
    "JARGON",
  );
  if (!items.length) {
    root.innerHTML += empty("词库还是空的", data.text || "在群里用 /黑话 记 命令添加词条后会出现在这里。", "message");
    return;
  }

  const wrap = document.createElement("div");
  wrap.className = "jargon-list";
  root.append(wrap);
  let current = "";
  let limit = 80;

  const startEdit = (index) => {
    const item = items.find((row) => row.index === index);
    const row = wrap.querySelector('[data-index="' + index + '"]');
    if (!item || !row) return;
    row.innerHTML =
      '<input class="input" data-f="term" value="' + esc(item.term) + '" placeholder="词条">' +
      '<textarea class="input" rows="3" data-f="meaning" placeholder="释义" style="margin-top:6px">' +
        esc(item.meaning) + '</textarea>' +
      '<input class="input" data-f="aliases" placeholder="别名，用、或逗号分开" value="' +
        esc((item.aliases || []).join("、")) + '" style="margin-top:6px">' +
      '<p class="muted" style="font-size:12px;margin:8px 0 0">保存会清掉按群的分义，之后所有群都用这一句。</p>' +
      '<div style="display:flex;gap:8px;margin-top:8px">' +
        '<button class="button small primary" data-save>保存</button>' +
        '<button class="button small" data-cancel>取消</button>' +
      '</div>';
    row.querySelector("[data-cancel]").addEventListener("click", render);
    row.querySelector("[data-save]").addEventListener("click", function () {
      action(this, async () => {
        await api("jargon/set", {
          method: "POST",
          body: {
            index: index,
            term: row.querySelector('[data-f="term"]').value,
            meaning: row.querySelector('[data-f="meaning"]').value,
            aliases: row.querySelector('[data-f="aliases"]').value,
          },
        });
        toast("已保存");
        window.dispatchEvent(new Event("console-refresh"));
      });
    });
  };

  const bind = () => {
    wrap.querySelectorAll("[data-edit]").forEach((button) => {
      button.addEventListener("click", () => startEdit(Number(button.dataset.edit)));
    });
    wrap.querySelectorAll("[data-del]").forEach((button) => {
      button.addEventListener("click", function () {
        const index = Number(button.dataset.del);
        const item = items.find((row) => row.index === index);
        if (!item) return;
        if (!window.confirm("删掉「" + item.term + "」？")) return;
        action(this, async () => {
          await api("jargon/delete", { method: "POST", body: { index: index } });
          toast("已删除");
          window.dispatchEvent(new Event("console-refresh"));
        });
      });
    });
    const more = wrap.querySelector("[data-more]");
    if (more) {
      more.addEventListener("click", () => {
        limit += 80;
        render();
      });
    }
  };

  const rowHtml = (item) => {
    const aliases = (item.aliases || []).length
      ? '<div class="muted" style="font-size:12px;margin-top:4px;line-height:1.5">别名：' +
          esc(item.aliases.join("、")) + '</div>'
      : "";
    const variants = (item.variants || []).length
      ? '<div class="muted" style="font-size:12px;margin-top:4px;line-height:1.5">按群：' +
          item.variants.map((v) =>
            esc(nameOf(v.gid) || v.gid) + " → " + esc(String(v.meaning || "").slice(0, 40)),
          ).join("；") + '</div>'
      : "";
    return '<div class="jargon-row" data-index="' + item.index + '">' +
      '<div class="jargon-body">' +
        '<div class="jargon-title"><strong>' + esc(item.term) + '</strong>' +
          '<span class="badge">' + esc(item.gid ? nameOf(item.gid) : "全局") + '</span>' +
          '<span class="muted" style="font-size:12px">权重 ' + item.weight + '</span>' +
        '</div>' +
        '<div class="jargon-meaning">' + esc(item.meaning) + '</div>' +
        aliases +
        variants +
      '</div>' +
      '<div class="jargon-actions">' +
        '<button class="button small" data-edit="' + item.index + '">编辑</button>' +
        '<button class="icon-button danger" data-del="' + item.index + '" aria-label="删除">' +
          icon("trash") + '</button>' +
      '</div>' +
    '</div>';
  };

  const render = () => {
    const q = current.trim();
    const rows = items.filter((item) => !q
      || item.term.includes(q)
      || (item.meaning || "").includes(q)
      || (item.aliases || []).some((alias) => alias.includes(q)));
    const shown = rows.slice(0, limit);
    wrap.innerHTML = shown.map(rowHtml).join("") +
      (rows.length > shown.length
        ? '<button class="button" data-more style="width:100%;margin-top:10px">显示更多（还有 ' +
            (rows.length - shown.length) + ' 条）</button>'
        : "") +
      (rows.length ? "" : '<p class="muted" style="font-size:12px">没有匹配的词条</p>');
    bind();
  };

  render();
  const search = root.querySelector("#jargon-search");
  search.addEventListener("input", () => {
    current = search.value;
    limit = 80;
    render();
  });
  root.querySelector("#jargon-merge").addEventListener("click", function () {
    action(this, async () => {
      const result = await api("jargon/merge", { method: "POST", body: {} });
      toast("合并了 " + (result.merged || 0) + " 条");
      window.dispatchEvent(new Event("console-refresh"));
    });
  });
}

/* ------------------------------------------------------------------ 称呼 */
export async function renderNames(root) {
  const data = await api("names");
  root.innerHTML = heading(
    "称呼",
    "以 QQ 号为准。只在作用群生效，其他群照旧用群名片；主人在任何群都叫「主人」。",
    "",
    "NAMES",
  );
  if (!data.ok) {
    root.innerHTML += empty("称呼表不可用", data.error || "", "user");
    return;
  }
  const groups = data.groups || [];
  const aliases = data.aliases || [];
  const people = data.people || [];

  const section = document.createElement("section");
  section.className = "group-section";
  let options = '<option value="">作用范围：全群</option>';
  groups.forEach(function (g) {
    options += '<option value="' + esc(g.gid) + '">只在 ' + esc(g.name || g.gid) + '</option>';
  });
  section.innerHTML =
    '<div class="group-heading"><strong>加一个称呼</strong><span class="group-line"></span></div>' +
    '<div class="card"><div style="display:flex;gap:9px;flex-wrap:wrap">' +
    '<input class="input" id="name-uid" placeholder="QQ 号" style="width:170px">' +
    '<input class="input" id="name-value" placeholder="叫法，例如 阿甲" style="width:200px">' +
    '<select class="input" id="name-scope" style="width:210px">' + options + '</select>' +
    '<button class="button primary" id="name-add">' + icon("plus") + ' 添加</button>' +
    '</div><p class="muted" style="font-size:12px;margin-top:10px">' +
    '不选群就是全群生效；选了群就只在这个群里这么叫。主人恒为「主人」，不用加。</p></div>';
  root.append(section);
  section.querySelector("#name-add").addEventListener("click", function () {
    action(this, async () => {
      const uid = section.querySelector("#name-uid").value.trim();
      const name = section.querySelector("#name-value").value.trim();
      const scope = section.querySelector("#name-scope").value;
      if (!uid || !name) {
        toast("QQ 号和叫法都要填");
        return;
      }
      const body = { uid: uid, name: name };
      if (scope) body.gid = scope;
      await api("names/set", { method: "POST", body: body });
      toast("已保存");
      window.dispatchEvent(new Event("console-refresh"));
    });
  });

  const cands = data.candidates || [];
  if (cands.length) {
    const csec = document.createElement("section");
    csec.className = "group-section";
    csec.innerHTML =
      '<div class="group-heading"><strong>学到的候选叫法</strong><span class="count">' +
      cands.length + '</span><span class="group-line"></span></div>' +
      '<div class="card"><p class="muted" style="font-size:12px;margin:0 0 10px">' +
      '不会自动生效，点「采用」才写进称呼表。</p>' +
      cands.map(function (c) {
        const hit = groups.find(function (g) { return g.gid === c.gid; });
        const how = c.source === "card" ? "群名片改过" : "有人这么叫";
        return '<div class="list-row"><span class="grow"><strong>' + esc(c.name) +
          '</strong> <span class="muted">→ ' + esc(c.uid) +
          (c.nick ? "（" + esc(c.nick) + "）" : "") + ' · ' +
          esc((hit && hit.name) || c.gid) + ' · ' + how + ' · ' + c.hits + ' 次</span></span>' +
          '<button class="button small primary" data-confirm="' + esc(c.key) + '">采用</button>' +
          '<button class="button small" data-dismiss="' + esc(c.key) + '">忽略</button></div>';
      }).join("") + '</div>';
    root.append(csec);
    csec.querySelectorAll("[data-confirm]").forEach(function (button) {
      button.addEventListener("click", function () {
        action(button, async () => {
          await api("names/confirm", { method: "POST", body: { key: button.dataset.confirm } });
          toast("已采用");
          window.dispatchEvent(new Event("console-refresh"));
        });
      });
    });
    csec.querySelectorAll("[data-dismiss]").forEach(function (button) {
      button.addEventListener("click", function () {
        action(button, async () => {
          await api("names/dismiss", { method: "POST", body: { key: button.dataset.dismiss } });
          toast("已忽略");
          window.dispatchEvent(new Event("console-refresh"));
        });
      });
    });
  }

  const list = document.createElement("section");
  list.className = "group-section";
  list.innerHTML =
    '<div class="group-heading"><strong>已设置的称呼</strong><span class="count">' +
    aliases.length + '</span><span class="group-line"></span></div>';
  const card = document.createElement("div");
  card.className = "card";
  if (!aliases.length) {
    card.innerHTML = '<p class="muted" style="font-size:12px">还没有设置，先挑一个最近说过话的人。</p>';
  } else {
    aliases.forEach(function (item) {
      const row = document.createElement("div");
      row.className = "list-row";
      const bits = [];
      if (item.name) bits.push("全群：" + esc(item.name));
      Object.keys(item.groups || {}).forEach(function (gid) {
        const hit = groups.find(function (g) { return g.gid === gid; });
        bits.push(esc((hit && hit.name) || gid) + "：" + esc(item.groups[gid]));
      });
      row.innerHTML =
        '<span class="grow"><strong>' + esc(item.uid) + '</strong> ' +
        (item.nick ? '<span class="muted">（最近名片 ' + esc(item.nick) + '）</span>' : "") +
        '<br><span class="muted" style="font-size:12px">' + bits.join(" · ") + '</span></span>' +
        '<button class="icon-button danger" data-del="' + esc(item.uid) + '" aria-label="删除">' +
        icon("trash") + '</button>';
      card.append(row);
    });
  }
  list.append(card);
  root.append(list);
  card.querySelectorAll("[data-del]").forEach(function (button) {
    button.addEventListener("click", function () {
      action(button, async () => {
        await api("names/delete", { method: "POST", body: { uid: button.dataset.del } });
        toast("已删除");
        window.dispatchEvent(new Event("console-refresh"));
      });
    });
  });

  const recent = document.createElement("section");
  recent.className = "group-section";
  recent.innerHTML =
    '<div class="group-heading"><strong>最近在作用群说过话的人</strong><span class="count">' +
    people.length + '</span><span class="group-line"></span></div>';
  const rcard = document.createElement("div");
  rcard.className = "card";
  if (!people.length) {
    rcard.innerHTML = '<p class="muted" style="font-size:12px">还没记录。等这几个群有人说话，或者直接在上面填 QQ 号。</p>';
  } else {
    people.forEach(function (p) {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML =
        '<span class="grow">' + esc(p.nick || "（没名片）") +
        ' <span class="muted">' + esc(p.uid) + '</span>' +
        (p.name ? ' <span class="badge">' + esc(p.name) + '</span>' : "") + '</span>' +
        '<button class="button small" data-fill="' + esc(p.uid) + '" data-nick="' +
        esc(p.nick || "") + '">用这个</button>';
      rcard.append(row);
    });
  }
  recent.append(rcard);
  root.append(recent);
  rcard.querySelectorAll("[data-fill]").forEach(function (button) {
    button.addEventListener("click", function () {
      section.querySelector("#name-uid").value = button.dataset.fill;
      section.querySelector("#name-value").value = button.dataset.nick || "";
      section.querySelector("#name-value").focus();
      section.scrollIntoView({ block: "center" });
    });
  });
}

/* ------------------------------------------------------------------ 敏感词 */
export async function renderSafety(root) {
  const data = await api("safety");
  root.innerHTML = heading(
    "敏感词",
    "命中即拦截；豁免短语里包含的词不算命中（用来避免“你妈妈”这种误伤）。",
    "",
    "SAFETY",
  );
  root.append(
    buildSafetyPanel("敏感词", "word", data.words, (item) => `${esc(item.w)}${item.note ? `<span class="muted">（${esc(item.note)}）</span>` : ""}`, "要拦的词（≥2 字）"),
  );
  root.append(
    buildSafetyPanel("豁免短语", "allow", data.allow, (item) => esc(item), "例如 你妈妈"),
  );
}

function buildSafetyPanel(title, kind, items, label, placeholder) {
  const section = document.createElement("section");
  section.className = "group-section";
  section.innerHTML = `<div class="group-heading"><strong>${title}</strong><span class="count">${items.length}</span><span class="group-line"></span></div>`;
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = items.length
    ? items
        .map(
          (item, index) => `<div class="list-row"><span class="grow">${label(item)}</span><button class="icon-button danger" data-del="${index}" aria-label="删除">${icon("trash")}</button></div>`,
        )
        .join("")
    : '<p class="muted" style="font-size:12px">还没有条目</p>';
  card.insertAdjacentHTML(
    "beforeend",
    `<div style="display:flex;gap:9px;margin-top:14px"><input class="input" id="add-${kind}" placeholder="${placeholder}"><button class="button primary" data-add="${kind}">添加</button></div>`,
  );
  section.append(card);

  card.querySelectorAll("[data-del]").forEach((button) => {
    button.addEventListener("click", () =>
      action(button, async () => {
        await api("safety/del", { method: "POST", body: { kind, index: Number(button.dataset.del) } });
        toast("已删除");
        window.dispatchEvent(new Event("console-refresh"));
      }),
    );
  });
  card.querySelector("[data-add]").addEventListener("click", (event) => {
    const input = card.querySelector(`#add-${kind}`);
    const value = input.value.trim();
    if (!value) return;
    action(event.currentTarget, async () => {
      const body = kind === "word" ? { word: value } : { phrase: value };
      await api(`safety/${kind === "word" ? "add" : "allow"}`, { method: "POST", body });
      toast("已添加");
      window.dispatchEvent(new Event("console-refresh"));
    });
  });
  return section;
}

/* ------------------------------------------------------------------ 日志 */
export async function renderLogs(root) {
  root.innerHTML = heading(
    "日志",
    "读取 app.log 的末尾。级别是按行里的 INFO / WARNING / ERROR 关键字识别的。",
    '<button class="button" data-refresh>刷新</button>',
    "LOGS",
  );
  const state = { level: "", n: 200 };
  const toolbar = document.createElement("div");
  toolbar.className = "section-toolbar";
  toolbar.innerHTML = `<div class="filter-tabs" id="log-tabs"></div><div style="display:flex;gap:9px"><select class="input" id="log-n" style="width:120px"><option value="200">200 行</option><option value="500">500 行</option><option value="1000">1000 行</option></select><span class="badge" id="log-file"></span></div>`;
  root.append(toolbar);
  const block = document.createElement("pre");
  block.className = "mono-block";
  block.id = "log-text";
  root.append(block);

  const tabs = document.getElementById("log-tabs");
  [...["", "INFO", "WARNING", "ERROR"]].forEach((level) => {
    const button = document.createElement("button");
    button.className = "filter-tab" + (level === state.level ? " active" : "");
    button.textContent = level || "全部";
    button.addEventListener("click", () => {
      state.level = level;
      tabs.querySelectorAll(".filter-tab").forEach((item) => item.classList.toggle("active", item === button));
      load();
    });
    tabs.append(button);
  });

  async function load() {
    block.innerHTML = '<span class="muted">加载中…</span>';
    try {
      const data = await api(`logs?n=${state.n}`);
      document.getElementById("log-file").textContent = data.error || `${data.lines.length} 行`;
      const lines = state.level ? data.lines.filter((line) => line.level === state.level) : data.lines;
      block.innerHTML = lines.length
        ? lines
            .map(
              (line) =>
                `<span class="log-line"><span class="lv ${esc(line.level)}">${esc(line.level)}</span><span class="msg">${esc(line.text)}</span></span>`,
            )
            .join("")
        : `<span class="muted">${data.error || "没有匹配的日志"}</span>`;
      block.scrollTop = block.scrollHeight;
    } catch (error) {
      block.innerHTML = `<span class="muted">${esc(error.message)}</span>`;
    }
  }
  document.getElementById("log-n").addEventListener("change", (event) => {
    state.n = Number(event.target.value);
    load();
  });
  root.querySelector("[data-refresh]")?.addEventListener("click", () => window.dispatchEvent(new Event("console-refresh")));
  await load();
}

/* ------------------------------------------------------------------ 提权 */
export async function renderElevate(root) {
  const data = await api("elevate");
  root.innerHTML = heading(
    "提权",
    "机器人提请、由你在这里签发的短时令牌。一条命令只能用一次，过期即作废。",
    "",
    "PRIVILEGE",
  );
  const pending = document.createElement("section");
  pending.className = "group-section";
  pending.innerHTML = `<div class="group-heading"><strong>待授权</strong><span class="count">${data.pending.length}</span><span class="group-line"></span></div>`;
  if (data.pending.length) {
    const grid = document.createElement("div");
    grid.className = "card-grid";
    grid.innerHTML = data.pending
      .map(
        (item) => `<div class="card"><div class="card-header"><span class="card-icon violet">${icon("key")}</span><div class="card-heading"><h3>提权请求</h3><div class="card-id">${esc(item.id)}</div></div></div><p class="card-description mono">${esc(item.cmd)}</p><div class="card-footer"><span>剩余 ${Math.floor(item.left / 60)} 分</span><div class="actions"><button class="button primary small" data-issue="${esc(item.id)}">签发令牌</button></div></div></div>`,
      )
      .join("");
    grid.querySelectorAll("[data-issue]").forEach((button) => {
      button.addEventListener("click", () =>
        action(button, async () => {
          const result = await api("elevate/issue", { method: "POST", body: { id: button.dataset.issue } });
          if (!result.ok) throw new Error(result.error || "签发失败");
          const view = dialog({
            title: "令牌已签发",
            description: "直接粘贴到 QQ 发送，一次性有效。",
            body: `<div class="token-box">/令牌 ${esc(result.token)}</div><p class="muted" style="font-size:11px">命令：${esc(result.cmd)}<br>有效期：${Math.floor(result.ttl / 60)} 分钟</p>`,
            footer: `<button class="button ghost" data-copy>复制</button><button class="button primary" data-close>知道了</button>`,
          });
          view.footer.querySelector("[data-copy]").onclick = () => copy(`/令牌 ${result.token}`);
          window.dispatchEvent(new Event("console-refresh"));
        }),
      );
    });
    pending.append(grid);
  } else {
    pending.innerHTML += `<div class="notice">${icon("lock")}<div>没有待授权的命令。机器人需要提权时会出现在这里。</div></div>`;
  }
  root.append(pending);

  const history = document.createElement("section");
  history.className = "group-section";
  history.innerHTML = `<div class="group-heading"><strong>最近签发</strong><span class="count">${data.history.length}</span><span class="group-line"></span></div>`;
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  wrap.innerHTML = `<table><thead><tr><th style="width:200px">时间</th><th>命令</th><th style="width:90px">有效期</th></tr></thead><tbody>${
    data.history
      .slice()
      .reverse()
      .map((item) => `<tr><td class="muted">${fmtTime(item.at)}</td><td class="mono">${esc(item.cmd)}</td><td>${Math.floor((item.ttl || 0) / 60)} 分</td></tr>`)
      .join("") || '<tr><td colspan="3" class="muted">还没签发过</td></tr>'
  }</tbody></table>`;
  history.append(wrap);
  root.append(history);
}
