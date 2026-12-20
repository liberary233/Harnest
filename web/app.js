(() => {
  const state = {
    agents: {},
    agentList: [],
    rooms: [],
    currentRoomId: null,
    roomDetail: null,
    activityFilter: "all",
    runMode: "direct",      // 'direct' | 'auto'
    liveStream: null,       // { agent_id, text, step_note }
    ws: null,
    reconnectTimer: null,
  };

  function isGijinkaOn() {
    return document.documentElement.dataset.gijinka === "on";
  }

  function useGijinka(agent) {
    return Boolean(isGijinkaOn() && agent?.has_gijinka);
  }

  function agentAvatarSrc(agent) {
    if (!agent) return "";
    if (useGijinka(agent)) return agent.avatar_url || agent.logo_url || "";
    return agent.logo_url || agent.avatar_url || "";
  }

  function agentThumbSrc(agent) {
    if (!agent) return "";
    if (useGijinka(agent)) return agent.card_url || agent.character_url || agent.avatar_url || "";
    return agent.logo_url || agent.avatar_url || "";
  }

  function avatarLogoClass(agent) {
    return (!useGijinka(agent) && agent?.logo_url) ? "is-logo" : "";
  }

  function agentMonogram(agent) {
    const words = String(agent?.name || agent?.id || "AI").trim().split(/\s+/);
    if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
    return words[0].slice(0, 2).toUpperCase();
  }

  function agentColor(agent) {
    if (["gpt", "claude", "gemini"].includes(agent?.id)) return `var(--${agent.id})`;
    if (agent?.accent && /^#[0-9a-f]{6}$/i.test(agent.accent)) return agent.accent;
    return "var(--text-muted)";
  }

  const $ = (sel) => document.querySelector(sel);

  // Also handle legacy events from a server that has not restarted yet.
  function compactError(text) {
    const timeout = text.match(/^Command timed out after (\d+)s\b/);
    if (timeout) return `调用超时（${timeout[1]} 秒）`;
    if (/RESOURCE_EXHAUSTED|Individual quota reached/i.test(text)) {
      const reset = text.match(/Resets in ((?:\d+[dhms])+)/i);
      return "额度已用尽（429）" + (reset ? `，预计 ${reset[1]} 后重置` : "");
    }
    return text.split("\n", 1)[0].slice(0, 120);
  }

  function statusDetail(st) {
    return st.status === "error" && st.detail ? compactError(st.detail) : st.detail;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatTime(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function statusLabel(st) {
    const map = {
      running: "运行中",
      waiting: "等待实验",
      idle: "暂无下一步",
      stalled: "进展停滞",
      blocked: "需要决策",
      consensus: "阶段对齐",
      done: "已完成",
      paused: "已暂停",
      failed: "失败",
    };
    return map[st] || st;
  }

  function agentStatusText(st) {
    const map = {
      idle: "空闲",
      thinking: "思考中",
      working: "执行中",
      retrying: "重试中",
      error: "异常",
    };
    return map[st] || st;
  }

  function kindLabel(kind) {
    const map = {
      command: "CMD",
      tool: "TOOL",
      file: "FILE",
      thought: "THINK",
      progress: "UPDATE",
      system: "SYS",
    };
    return map[kind] || kind.toUpperCase();
  }

  const mentionKinds = new Map([
    ["claude", "claude"], ["gpt", "gpt"], ["codex", "gpt"],
    ["gemini", "gemini"], ["antigravity", "gemini"], ["agy", "gemini"],
    ["all", "all"], ["everyone", "all"],
  ]);

  function mentionBadge(name) {
    const kind = mentionKinds.get(name.slice(1).toLowerCase());
    return kind ? `<span class="mention mention-${kind}">${escapeHtml(name)}</span>` : null;
  }

  function highlightMentions(html) {
    const aliasMap = new Map();
    for (const a of (state.agentList || [])) {
      aliasMap.set(a.id.toLowerCase(), a);
      for (const al of (a.aliases || [])) aliasMap.set(String(al).toLowerCase(), a);
    }
    return html.replace(/@([a-zA-Z0-9_-]+)\b/g, (full, raw) => {
      const badge = mentionBadge(full);
      if (badge) return badge;
      const matched = aliasMap.get(raw.toLowerCase());
      if (matched) {
        return `<span class="mention mention-dynamic" style="--mention-color:${agentColor(matched)}">${full}</span>`;
      }
      return full;
    });
  }

  // Protect TeX before Markdown splits table pipes, lines or emphasis.
  const mathCache = new Map();
  function protectMath(source, slots) {
    if (!window.katex) return source;
    // Skip fenced/inline code, links and escaped dollars before matching delimiters.
    const tokens =
      /^[ \t]*~{3,}[^\n]*\n[\s\S]*?(?:^[ \t]*~{3,}[ \t]*$|(?![\s\S]))|^[ \t]*```[^\n]*\n[\s\S]*?(?:^[ \t]*```[ \t]*$|(?![\s\S]))|`[^`\n]*`|!?\[[^\]\n]*\]\([^)\s]+\)|\\\$|\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\((.+?)\\\)|\$(?![\s$])((?:\\.|[^$\\\n`])+?)(?<!\s)\$(?!\d)/gm;
    return source.replace(tokens, (raw, block, bracket, paren, dollar) => {
      const tex = block ?? bracket ?? paren ?? dollar;
      if (!tex || tex.length > 12000) return raw;
      let html = mathCache.get(raw);
      if (!html) {
        try {
          html = window.katex.renderToString(tex, {
            displayMode: block != null || bracket != null,
            trust: false,
            throwOnError: true,
            maxExpand: 500,
            maxSize: 20,
          });
        } catch {
          html = escapeHtml(raw);
        }
        if (mathCache.size >= 256) mathCache.delete(mathCache.keys().next().value);
        mathCache.set(raw, html);
      }
      return "\uE000MATH" + (slots.push({ html, raw }) - 1) + "\uE001";
    });
  }

  const md = markdownit({ html: false, linkify: true, breaks: true }).use(markdownitFootnote);
  const rules = md.renderer.rules;
  const validLink = md.validateLink;
  md.validateLink = (url) => /^file:\/\/\//i.test(url) || validLink(url);
  rules.text = (tokens, i, options, env) =>
    highlightMentions(escapeHtml(tokens[i].content)).replace(
      /\uE000MATH(\d+)\uE001/g,
      (_, n) => env.slots[n]?.html || "",
    );
  rules.table_open = () => '<div class="md-table-wrap"><table>';
  rules.table_close = () => "</table></div>";
  rules.list_item_open = (tokens, i, opts, env, renderer) => {
    const text = tokens[i + 2]?.children?.[0];
    const task = text?.type === "text" && text.content.match(/^\[([ xX])\]\s+/);
    if (!task) return renderer.renderToken(tokens, i, opts);
    text.content = text.content.slice(task[0].length);
    return '<li class="check-item"><input disabled type="checkbox" ' + (task[1] === " " ? "" : "checked") + "> ";
  };
  rules.blockquote_open = (tokens, i) => {
    const t = tokens[i + 2]?.children?.[0];
    const alert = t?.type === "text" && t.content.match(/^\[!(NOTE|TIP|WARNING|IMPORTANT|CAUTION)\]/i);
    if (!alert) return "<blockquote>";
    t.content = t.content.slice(alert[0].length);
    return '<blockquote class="notice"><strong>' + alert[1] + "</strong>";
  };
  function fileName(path) {
    const name = path.split("/").pop().split(/[?#]/)[0];
    try { return decodeURIComponent(name); } catch { return name; }
  }
  function linkMarkup(href, label, env, image) {
    const url = escapeHtml(href);
    if (/^https?:\/\//i.test(href))
      return `<a target="_blank" rel="noopener noreferrer" href="${url}">${label}</a>`;
    if (!env.base || /^(?!file:\/\/\/)[a-z][\w+.-]*:|^\/\//i.test(href.replace(/:\d+(?::\d+)?$/, "")))
      return `<span class="md-file-ref" title="${url}">${label}</span>`;
    if (state.roomDetail?.chat_v2 === false && !/\.(png|jpe?g|gif|webp|svg|html?)$/i.test(href))
      return `<span class="md-file-ref" title="${url}">${label}</span>`;
    const src = env.base + "?href=" + encodeURIComponent(href);
    const body =
      image && /\.(png|jpe?g|webp|gif|svg)$/i.test(href)
        ? `<img class="md-image" loading="lazy" src="${src}" alt="${label}">`
        : label;
    const name = fileName(href);
    const ext = name.split(".").pop().toLowerCase();
    const download = state.roomDetail?.download_extensions?.includes(ext)
      ? ` download="${escapeHtml(name)}"` : "";
    return `<a${download} data-file="${url}" target="_blank" rel="noopener noreferrer" href="${src}">${body}</a>`;
  }
  rules.image = (ts, i, o, e) => linkMarkup(ts[i].attrGet("src"), escapeHtml(ts[i].content), e, true);
  rules.link_open = (ts, i, o, e) => {
    const html = linkMarkup(ts[i].attrGet("href"), "", e, false);
    return html.slice(0, html.lastIndexOf("</"));
  };
  rules.link_close = (ts, i, o, e) => {
    let n = i - 1;
    while (n >= 0 && ts[n].type !== "link_open") n--;
    return n >= 0 && linkMarkup(ts[n].attrGet("href"), "", e, false).endsWith("</span>") ? "</span>" : "</a>";
  };
  const literal = (text, env) => text.replace(/\uE000MATH(\d+)\uE001/g, (_, n) => env?.slots[n]?.raw || "");
  rules.code_inline = (ts, i, o, env) => {
    const code = literal(ts[i].content, env);
    // Some agents wrap mentions in backticks. Keep commands and package names literal.
    const badge = code.startsWith("@") ? mentionBadge(code) : null;
    return badge ?? "<code>" + escapeHtml(code) + "</code>";
  };
  rules.fence = rules.code_block = (ts, i, o, env) => {
    const lang = ts[i].info.trim().split(/\s/)[0].toLowerCase();
    const code = literal(ts[i].content, env);
    let html = escapeHtml(code);
    if (code.length < 50000 && hljs.getLanguage(lang)) {
      html = hljs.highlight(code, { language: lang, ignoreIllegals: true }).value;
    }
    return `<section class="source-block"><header><span>${escapeHtml(lang || "text")}</span>
        ${lang === "mermaid" ? '<button data-code="diagram">查看图表</button>' : ""}
        <button data-code="view">放大</button><button data-code="lines">行号</button><button data-code="wrap">换行</button><button data-code="fold">折叠</button>
        <button data-code="copy">复制</button></header><pre class="md-code"><code>${html}</code></pre></section>`;
  };
  // Codex sends opaque source IDs without a URL map. Keep the stored text intact.
  function displayAgentText(agentId, text) {
    if (agentId !== "gpt" || !text) return text;
    return text.replace(/\uE200cite(?:\uE202turn\d+[a-z]+\d+)+\uE201/g, "")
      .replace(/\uE200(?:c|ci|cit|cite[^\uE201\n]*)?$/, "");
  }

  function renderMarkdown(text, messageId) {
    const base =
      messageId && state.roomDetail?.room.repo_path
        ? `/api/rooms/${encodeURIComponent(state.roomDetail.room.id)}/messages/${messageId}/artifact`
        : null;
    const slots = [];
    try {
      const src = protectMath(
        String(text || "")
          .replace(/\r\n/g, "\n")
          .replace(/[\0\uE000]/g, ""),
        slots,
      );
      // Shield literal pipes in code spans within table rows before cell splitting.
      const lines = src.split("\n");
      let fence = "",
        table = false;
      for (let i = 0; i < lines.length; i++) {
        const marker = lines[i].match(/^\s*(`{3,}|~{3,})/);
        if (marker) {
          if (!fence) fence = marker[1];
          else if (marker[1].startsWith(fence)) fence = "";
          table = false;
        }
        if (fence || !lines[i].includes("|")) {
          table = false;
          continue;
        }
        if (/^\s*\|?\s*:?-+:?\s*\|/.test(lines[i + 1] || "")) table = true;
        if (table) lines[i] = lines[i].replace(/`[^`]+`/g, (code) => code.replace(/(?<!\\)\|/g, "\\|"));
      }
      return md.render(lines.join("\n"), { base, slots, docId: "m" + (messageId || "live") });
    } catch {
      return "<pre>" + escapeHtml(text) + "</pre>";
    }
  }

  async function copyText(text, button) {
    try {
      await navigator.clipboard.writeText(text);
      const label = button.textContent;
      button.textContent = "已复制";
      setTimeout(() => (button.textContent = label), 1200);
    } catch {
      prompt("复制内容", text);
    }
  }
  document.addEventListener("click", (event) => {
    const b = event.target.closest("button[data-code]");
    if (!b) return;
    const pre = b.closest(".source-block").querySelector("pre");
    switch (b.dataset.code) {
      case "copy":
        return copyText(pre.querySelector("code").textContent, b);
      case "view":
        const block = b.closest(".source-block").cloneNode(true);
        block.querySelector("pre").hidden = false;
        block.querySelector('[data-code="view"]').remove();
        openReader("代码");
        pane.append(block);
        break;
      case "lines": {
        const old = pre.querySelector(".gutter");
        if (old) old.remove();
        else {
          const count = pre.textContent.replace(/\n$/, "").split("\n").length;
          const gutter = document.createElement("span");
          gutter.className = "gutter";
          gutter.setAttribute("aria-hidden", "true");
          gutter.textContent = Array.from({ length: count }, (_, i) => i + 1).join("\n");
          pre.prepend(gutter);
          pre.classList.remove("wrap");
        }
        break;
      }
      case "fold":
        pre.hidden = !pre.hidden;
        b.textContent = pre.hidden ? "展开" : "折叠";
        break;
      case "wrap":
        pre.querySelector(".gutter")?.remove();
        b.setAttribute("aria-pressed", pre.classList.toggle("wrap"));
        break;
      case "diagram":
        showDiagram(pre.textContent);
        break;
    }
  });

  const reader = $("#reader"),
    pane = $("#file-body"),
    fileActions = $("#file-actions");
  let previewVersion = 0,
    gallery = [],
    currentImage = 0;
  function openReader(name, url = "") {
    $("#file-name").textContent = name;
    $("#file-open").hidden = !url;
    $("#file-open").href = url;
    fileActions.replaceChildren();
    pane.replaceChildren();
    pane.scrollTop = 0;
    pane.scrollLeft = 0;
    gallery = [];
    if (!reader.open) reader.showModal();
    return ++previewVersion;
  }
  reader.onclose = () => {
    previewVersion++;
    pane.replaceChildren();
    gallery = [];
  };
  $("#file-close").onclick = () => reader.close();
  reader.onclick = (e) => {
    if (e.target === reader && e.clientX < reader.getBoundingClientRect().left) reader.close();
  };
  function action(label, fn) {
    const b = document.createElement("button");
    b.textContent = label;
    b.onclick = fn;
    fileActions.append(b);
  }
  function showDiagram(text) {
    openReader("Mermaid");
    const frame = document.createElement("iframe");
    frame.sandbox = "allow-scripts";
    frame.onload = () => frame.contentWindow.postMessage(text, "*");
    frame.src = "/assets/chat/diagram.html";
    pane.append(frame);
  }
  function showImage(urls, index) {
    const url = urls[index];
    openReader("图片 " + (index + 1) + " / " + urls.length, url);
    gallery = urls;
    currentImage = index;
    if (urls.length > 1) {
      action("上一张", () => showImage(urls, (index + urls.length - 1) % urls.length));
      action("下一张", () => showImage(urls, (index + 1) % urls.length));
    }
    if (urls.length > 1)
      action("并排对比", () => {
        const group = document.createElement("div");
        group.className = "compare";
        for (const src of urls) {
          const image = new Image();
          image.src = src;
          image.onclick = () => showImage(urls, urls.indexOf(src));
          group.append(image);
        }
        pane.replaceChildren(group);
      });
    const img = new Image();
    img.alt = "预览";
    img.src = url;
    img.onerror = () => (pane.textContent = "图片不可用，文件可能已移动。");
    img.onclick = () => img.classList.toggle("zoomed");
    action("原尺寸", () => {
      pane.replaceChildren(img);
      img.onclick();
    });
    if (!/\.svg(?:$|[?#])/i.test(url))
      action("标注", () => {
        if (!img.naturalWidth) return;
        const room = state.currentRoomId;
        const c = document.createElement("canvas");
        const ratio = Math.min(1, 2048 / Math.max(img.naturalWidth, img.naturalHeight));
        c.width = Math.round(img.naturalWidth * ratio);
        c.height = Math.round(img.naturalHeight * ratio);
        const ctx = c.getContext("2d");
        ctx.drawImage(img, 0, 0, c.width, c.height);
        ctx.strokeStyle = "#ed4040";
        ctx.lineWidth = Math.max(3, c.width / 300);
        ctx.lineCap = "round";
        const xy = (e) => {
          const r = c.getBoundingClientRect();
          return [((e.clientX - r.left) * c.width) / r.width, ((e.clientY - r.top) * c.height) / r.height];
        };
        c.onpointerdown = (e) => {
          c.setPointerCapture(e.pointerId);
          ctx.beginPath();
          ctx.moveTo(...xy(e));
        };
        c.onpointermove = (e) => {
          if (c.hasPointerCapture(e.pointerId)) {
            ctx.lineTo(...xy(e));
            ctx.stroke();
          }
        };
        fileActions.replaceChildren();
        action("取消", () => showImage(urls, index));
        action("加入输入框", () =>
          c.toBlob((blob) => {
            if (!blob || room !== state.currentRoomId) return;
            addImages([new File([blob], "标注.png", { type: "image/png" })]);
            reader.close();
          }),
        );
        pane.replaceChildren(c);
      });
    pane.append(img);
  }
  reader.onkeydown = (e) => {
    if (gallery.length > 1 && ["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      showImage(gallery, (currentImage + gallery.length + (e.key === "ArrowLeft" ? -1 : 1)) % gallery.length);
    }
  };
  function jsonNode(key, value) {
    const complex = value !== null && typeof value === "object";
    const el = document.createElement(complex ? "details" : "pre");
    if (!complex) el.textContent = key + "  " + JSON.stringify(value);
    else {
      const label = document.createElement("summary");
      const keys = Object.keys(value);
      label.textContent = key + "  (" + keys.length + ")";
      el.append(label);
      el.ontoggle = () => {
        if (!el.open || el.childElementCount > 1) return;
        for (const k of keys.slice(0, 500)) el.append(jsonNode(k, value[k]));
        if (keys.length > 500) el.append("仅展示前 500 项");
      };
    }
    return el;
  }
  async function previewFile(link) {
    const url = link.href,
      path = link.dataset.file;
    const name = fileName(path);
    const ext = name.split(/[#:?]/)[0].split(".").pop().toLowerCase();
    const version = openReader(name, url);
    if (["png", "jpg", "jpeg", "webp", "gif", "svg"].includes(ext)) return showImage([url], 0);
    if (["pdf", "mp4", "webm", "mp3", "wav"].includes(ext)) {
      const media = document.createElement(ext === "pdf" ? "iframe" : "video");
      media.controls = true;
      media.src = url;
      pane.append(media);
      return;
    }
    pane.textContent = "正在读取…";
    try {
      const res = await fetch(url);
      if (!res.ok || !res.headers.get("content-type")?.startsWith("text/plain"))
        throw Error(
          res.status === 413 ? "文件超过 2 MB，请在本地查看" : "文件不可预览，请核对项目目录、文件名及格式。",
        );
      const text = await res.text();
      if (version !== previewVersion) return;
      pane.replaceChildren();
      if (ext === "md" && text.length <= 100000) pane.innerHTML = renderMarkdown(text);
      else if (["csv", "tsv"].includes(ext)) {
        const data = Papa.parse(text, { delimiter: ext === "csv" ? "," : "\t", preview: 501 }).data;
        const table = document.createElement("table");
        for (const row of data.slice(0, 500)) {
          const tr = table.insertRow();
          for (const c of row.slice(0, 60)) tr.insertCell().textContent = c;
        }
        if (data.length > 500 || data.some((r) => r.length > 60)) pane.append("预览上限为 500 行、60 列");
        pane.append(table);
      } else if (ext === "json") {
        const tree = jsonNode("JSON", JSON.parse(text));
        tree.open = true;
        pane.append(tree);
      } else {
        pane.innerHTML = rules.fence([{ info: ext, content: text }], 0);
        const line = path.match(/(?:#L|:)(\d+)/)?.[1];
        if (line) {
          const pre = pane.querySelector("pre");
          pre.style.maxHeight = "70vh";
          pre.scrollTop = (Number(line) - 1) * parseFloat(getComputedStyle(pre.querySelector("code")).lineHeight);
        }
        if (ext === "log") {
          action("搜索", () => {
            const term = prompt("日志关键词");
            if (term)
              pane.querySelector("code").textContent =
                text
                  .split("\n")
                  .filter((l) => l.includes(term))
                  .join("\n") || "没有匹配行";
          });
          action("还原", () => (pane.querySelector("code").textContent = text));
        }
      }
    } catch (err) {
      if (version === previewVersion) pane.textContent = err.message;
    }
  }
  // Probe only visible documents. Re-check on click so a restored file works immediately.
  async function checkDocument(link) {
    try {
      const res = await fetch(link.href, {method:"HEAD", cache:"no-store"});
      if (!link.isConnected) return false;
      link.classList.toggle("unavailable", !res.ok);
      link.title = res.ok ? fileName(link.dataset.file) :
        "原文件不存在或不在可访问范围内，点击查看路径";
      return res.ok;
    } catch { return false; }
  }
  const documents = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      documents.unobserve(entry.target);
      checkDocument(entry.target);
    }
  });
  function fileCards(row, m) {
    const files = new Map();
    const attachmentBase = "/api/rooms/" + encodeURIComponent(state.roomDetail.room.id) + "/attachments/";
    for (const f of m.meta?.files || []) {
      const a = document.createElement("a");
      a.href = attachmentBase + f.key;
      a.dataset.file = f.name;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      files.set(f.name, a);
    }
    row.querySelectorAll(".image-gallery a").forEach((a, i) => {
      if (m.meta?.originals?.[i]) a.href = attachmentBase + m.meta.originals[i];
    });
    for (const a of row.querySelectorAll("a[data-file]")) {
      if (a.hasAttribute("download") || /\.pdf$/i.test(a.dataset.file)) {
        if (a.parentElement.tagName === "P" && a.parentElement.childNodes.length === 1)
          a.classList.add("document-link");
        documents.observe(a);
        continue;
      }
      if (
        !a.querySelector("img") &&
        /\.(?:md|csv|tsv|json|pdf|html?|svg|png|jpe?g|mp4|webm|diff|patch|log)$/i.test(a.dataset.file)
      )
        files.set(a.dataset.file, a);
    }
    if (!files.size) return;
    const cards = document.createElement("div");
    cards.className = "file-cards";
    for (const [name, a] of files) {
      const card = a.cloneNode(false);
      card.title = name;
      card.textContent = fileName(name) + " ↗";
      cards.append(card);
    }
    row.querySelector(".msg-body")?.append(cards);
  }
  $("#chat-stream").addEventListener("click", (e) => {
    const a = e.target.closest("a");
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey) return;
    if (a.dataset.file && (a.hasAttribute("download") || /\.pdf$/i.test(a.dataset.file))) {
      e.preventDefault();
      const roomId = state.currentRoomId;
      checkDocument(a).then(ok => {
        if (roomId !== state.currentRoomId || !a.isConnected) return;
        if (!ok) {
          openReader(fileName(a.dataset.file));
          let path = a.dataset.file;
          try { path = decodeURIComponent(path); } catch {}
          pane.textContent = "无法读取原文件。请确认它仍位于房间项目中。";
          const code = document.createElement("p");
          code.textContent = path;
          pane.append(code);
          action("复制路径", () => navigator.clipboard.writeText(path));
        } else if (a.hasAttribute("download")) {
          const save = document.createElement("a");
          save.href = a.href;
          save.download = a.download;
          save.click();
        } else previewFile(a);
      });
      return;
    }
    if (a.querySelector("img") && (a.dataset.file || a.closest(".image-gallery"))) {
      e.preventDefault();
      const all = [...a.closest(".msg-bubble").querySelectorAll("a")].filter(
        (n) => n.querySelector("img") && n.offsetWidth,
      );
      showImage(
        all.map((n) => n.href),
        all.indexOf(a),
      );
    } else if (a.dataset.file && !/\.html?(?:[#?]|$)/i.test(a.dataset.file)) {
      e.preventDefault();
      previewFile(a);
    }
  });

  function systemMessage(raw) {
    const text = raw.replace(/\r\n?/g, "\n").trim();
    const [header, ...sections] = text.split(/\n+(?=### (?:触发详情|节点 GPU 快照|最新日志尾部)(?: |\n|$))/);
    const content = header.replace(/(⚠️ 调用失败：)([\s\S]*)/, (_, prefix, detail) => prefix + compactError(detail));
    if (!sections.length && !content.includes("\n") && content.length <= 100 && !content.includes("后台任务 ")) {
      return '<div class="msg-system-pill">' + escapeHtml(content) + '</div>';
    }

    // Keep job output literal, even when a terminal prints Markdown or HTML.
    const exit = content.match(/^后台任务 (.+?) \/ ([a-f0-9]{32})(?:（(.*?)）)? 已退出，退出码 (-?\d+)。([\s\S]*)$/i);
    let summary = '<div class="job-summary">' + escapeHtml(content) + '</div>';
    if (exit) {
      const [, host, token, label, code, note] = exit;
      summary = `<div class="job-heading"><strong>${escapeHtml(label || "后台任务")}</strong>
        <span class="job-exit ${code === "0" ? "ok" : "failed"}">已退出 · 退出码 ${code}</span></div>
        <div class="job-id">${escapeHtml(host)} / ${token}</div>
        <div class="job-summary">${escapeHtml(note)}</div>`;
    }
    const diagnostics = sections.map(section => {
      const [title, ...lines] = section.slice(4).split("\n");
      const path = title.match(/^最新日志尾部 \(`(.*)`\)$/);
      const body = lines.join("\n").replace(/^```\n([\s\S]*)\n```$/, "$1").replace(/^`([^`\n]*)`$/, "$1");
      const log = title.startsWith("最新日志尾部");
      return `<details class="job-section"${log ? "" : " open"}>
        <summary>${escapeHtml(path ? "最新日志尾部" : title)}${log ? " · " + body.split("\n").length + " 行" : ""}</summary>
        ${path ? '<div class="job-id">' + escapeHtml(path[1]) + '</div>' : ""}
        <pre tabindex="0"><code>${escapeHtml(body)}</code></pre></details>`;
    }).join("");
    return '<div class="msg-system-card">' + summary + diagnostics + '</div>';
  }

  function highlightContent(text) {
    return highlightMentions(escapeHtml(text));
  }

  function highlightDiff(diff) {
    if (!diff) return '<span style="color:var(--text-dim)">暂无改动</span>';
    return diff
      .split("\n")
      .map((line) => {
        const esc = escapeHtml(line);
        if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-add">${esc}</span>`;
        if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-del">${esc}</span>`;
        if (line.startsWith("@@") || line.startsWith("diff ") || line.startsWith("+++")) return `<span class="diff-hunk">${esc}</span>`;
        return esc;
      })
      .join("\n");
  }

  async function fetchJson(url, opts = undefined) {
    const res = await fetch(url, opts);
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        if (j.detail) msg = j.detail;
      } catch {}
      throw new Error(msg);
    }
    return res.json();
  }

  function applyMembers(agents) {
    state.agentList = agents;
    state.agents = Object.fromEntries(agents.map(a => [a.id, a]));
    if (state.roomDetail) state.roomDetail.agents = agents;
    renderAgentCards();
  }

  async function saveAgentConfig(agentId, patch) {
    const roomId = state.roomDetail?.room.id;
    if (!roomId || roomId !== state.currentRoomId) return;
    try {
      const res = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/agents/config`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agent_id: agentId, ...patch }),
      });
      if (roomId !== state.currentRoomId) return;
      applyMembers(res.agents);
      const badge = document.querySelector(`.saved-flash[data-saved="${agentId}"]`);
      if (badge) {
        badge.classList.add("show");
        setTimeout(() => badge.classList.remove("show"), 1400);
      }
    } catch (err) {
      if (roomId !== state.currentRoomId) return;
      renderAgentCards();
      alert(`房间设置保存失败：${err.message}`);
    }
  }

  async function removeRoomAgent(agentId) {
    const roomId = state.roomDetail?.room.id;
    if (!roomId || roomId !== state.currentRoomId) return;
    const name = state.agents[agentId]?.name || agentId;
    if (!confirm(`确定将 ${name} 移出当前房间吗？（历史聊天记录会保留，之后随时可从角色库重新邀请）`)) return;
    try {
      const res = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/agents/${encodeURIComponent(agentId)}`, {
        method: "DELETE",
      });
      if (roomId !== state.currentRoomId) return;
      applyMembers(res.agents);
      if (rosterDialog.open) renderRosterInspector();
    } catch (err) {
      alert(`移出失败：${err.message}`);
    }
  }

  function positionOnDemandMenu() {
    const menu = $("#on-demand-menu");
    const btn = $("#on-demand-btn");
    if (!menu || !btn || !menu.matches(":popover-open")) return;
    const rect = btn.getBoundingClientRect();
    const mw = menu.offsetWidth || 280;
    const mh = menu.offsetHeight || 180;
    menu.style.left = Math.max(8, Math.min(rect.left, innerWidth - mw - 8)) + "px";
    menu.style.top = Math.max(8, rect.top - mh - 8) + "px";
  }

  function renderOnDemandControls() {
    const summaryEl = $("#on-demand-summary");
    const listEl = $("#on-demand-list");
    const btnEl = $("#on-demand-btn");
    if (!summaryEl || !listEl || !btnEl) return;
    const inRoom = Boolean(state.currentRoomId && state.currentRoomId === state.roomDetail?.room.id);
    const activeOnDemand = state.agentList.filter((a) => !a.standby && a.on_demand);
    summaryEl.textContent = activeOnDemand.length
      ? activeOnDemand.map((a) => a.name).join(", ")
      : "无";
    btnEl.disabled = !inRoom || !state.agentList.length;
    listEl.innerHTML = state.agentList.map((a) => `
      <label class="on-demand-item">
        <input type="checkbox" data-od-pop="${escapeHtml(a.id)}" ${a.on_demand ? "checked" : ""} ${a.standby || !inRoom ? "disabled" : ""} />
        <img class="${avatarLogoClass(a)}" src="${agentAvatarSrc(a)}" alt="" />
        <strong>${escapeHtml(a.name)}</strong>
        <span>${a.standby ? "已待命" : (a.on_demand ? "按需" : "主力")}</span>
      </label>
    `).join("");
    listEl.querySelectorAll("[data-od-pop]").forEach((cb) => {
      cb.addEventListener("change", () => saveAgentConfig(cb.dataset.odPop, { on_demand: cb.checked }));
    });
  }

  function renderDynamicAgentControls() {
    const qmBox = $("#quick-mentions");
    if (qmBox) {
      qmBox.innerHTML = state.agentList.map((a) => {
        const cls = ["gpt", "gemini", "claude"].includes(a.id) ? `qm-btn qm-${a.id}` : "qm-btn";
        const standby = Boolean(a.standby);
        return `<button type="button" class="${cls}" data-mention="@${escapeHtml(a.id)} " style="--agent-accent:${agentColor(a)}" ${standby ? "disabled" : ""} title="${standby ? "本房间已待命，请先在 AI 成员中解除" : `点名 @${escapeHtml(a.name)}`}">@${escapeHtml(a.name)}</button>`;
      }).join("");
      qmBox.querySelectorAll(".qm-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const input = $("#composer-input");
          const token = btn.dataset.mention;
          if (!input.value.includes(token.trim())) {
            input.value = `${token}${input.value}`;
          }
          input.focus();
        });
      });
    }

    renderOnDemandControls();

    const filterBox = $("#activity-filters");
    if (filterBox) {
      const activeIds = new Set(["all", ...state.agentList.map((a) => a.id)]);
      if (!activeIds.has(state.activityFilter)) state.activityFilter = "all";
      filterBox.innerHTML = [
        `<button class="filter-pill ${state.activityFilter === "all" ? "active" : ""}" data-filter="all">全部</button>`,
        ...state.agentList.map((a) =>
          `<button class="filter-pill ${state.activityFilter === a.id ? "active" : ""}" data-filter="${escapeHtml(a.id)}">${escapeHtml(a.name)}</button>`
        ),
      ].join("");
      filterBox.querySelectorAll(".filter-pill").forEach((btn) => {
        btn.addEventListener("click", () => {
          filterBox.querySelectorAll(".filter-pill").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          state.activityFilter = btn.dataset.filter;
          renderActivities();
        });
      });
    }
  }

  function renderAgentCards() {
    const container = $("#agent-cards");
    const inRoom = state.currentRoomId && state.currentRoomId === state.roomDetail?.room.id;
    const ready = inRoom && state.agentList.every(a => typeof a.standby === "boolean");
    $("#member-scope").textContent = ready ? "仅本房间 · 下轮生效" : inRoom ? "等待服务升级" : "本机已解锁成员";
    renderDynamicAgentControls();
    const states = state.roomDetail?.agent_states || {};
    $("#portraits").innerHTML = state.agentList.map((a) => {
      const status = states[a.id]?.status || "idle";
      return `<span title="${escapeHtml(a.name)} · ${escapeHtml(a.standby ? "本房间待命" : agentStatusText(status))}">
        <img class="${avatarLogoClass(a)}" src="${agentAvatarSrc(a)}" alt="${escapeHtml(a.name)}">
        <i class="status-dot ${escapeHtml(status)}" style="--agent-accent:${agentColor(a)}"></i>
      </span>`;
    }).join("");
    if (!state.agentList.length) {
      container.innerHTML = '<div class="empty-state-sm">本机暂未检测到已解锁的 AI CLI，请点击下方「管理角色库」查看安装与解锁指引。</div>';
      renderTypingBar();
      return;
    }
    container.innerHTML = state.agentList
      .map((a) => {
        const st = states[a.id] || { status: "idle", detail: "待命中" };
        const isActive = st.status === "thinking" || st.status === "working" || st.status === "retrying";

        const detail = a.standby ? (isActive ? "本轮结束后待命" : "本房间待命 · 不接受点名")
          : (!st.detail || st.detail === "待命中" ? agentStatusText(st.status) : statusDetail(st));
        const models = [...(a.model_options || [])];
        if (a.model && !models.some((option) => option.id === a.model)) {
          models.unshift({ id: a.model, label: a.model });
        }
        const modelOpts = models
          .map((m) => `<option value="${escapeHtml(m.id)}" ${m.id === a.model ? "selected" : ""}>${escapeHtml(m.label)}</option>`)
          .join("");
        const effortOpts = (a.effort_options || [])
          .map((e) => `<option value="${escapeHtml(e)}" ${e === a.effort ? "selected" : ""}>${escapeHtml(e)}</option>`)
          .join("");

        return `
          <div class="agent-card ${isActive ? "active-turn" : ""}"
               style="--agent-accent:${agentColor(a)}"
               data-agent-id="${a.id}">
            <div class="agent-card-top" data-open-modal="${a.id}">
              <img class="agent-portrait-thumb ${avatarLogoClass(a)}" src="${agentThumbSrc(a)}" alt="${a.name}" />
              <div class="agent-card-body">
                <div class="agent-name-row">
                  <span class="agent-name">${escapeHtml(a.name)}<span class="saved-flash" data-saved="${a.id}">已保存</span></span>
                  <span class="agent-auth-tag">${escapeHtml(a.auth_mode)}</span>
                </div>
                <div class="agent-harness" title="${escapeHtml(a.harness)}">${escapeHtml(a.role)}</div>
                <div class="agent-status-line" title="${escapeHtml(detail)}">
                  <span class="status-dot ${escapeHtml(st.status || "idle")}"></span>
                  <span>${escapeHtml(detail)}</span>
                </div>
              </div>
            </div>
            <div class="agent-card-flags">
              <div class="agent-card-flag-checks">
                <label class="standby-option">
                  <input type="checkbox" data-standby="${a.id}" ${a.standby ? "checked" : ""} />
                  待命
                </label>
                <label class="standby-option" title="自动推进时仅被 @点名 或指派时参与">
                  <input type="checkbox" data-ondemand="${a.id}" ${a.on_demand ? "checked" : ""} ${a.standby ? "disabled" : ""} />
                  按需 @点名
                </label>
              </div>
              ${ready ? `<button type="button" class="agent-remove-btn" data-remove-member="${a.id}" ${(state.agentList.length <= 1 || state.roomDetail?.is_running) ? "disabled" : ""} title="${state.agentList.length <= 1 ? "房间至少保留 1 位成员" : state.roomDetail?.is_running ? "运行中无法移出" : "移出本房间"}">移出</button>` : ""}
            </div>
            <div class="agent-config-row">
              <select class="agent-select" data-cfg-model="${a.id}" title="${a.name} 模型">${modelOpts}</select>
              <select class="agent-select" data-cfg-effort="${a.id}" title="${a.name} 思考模式">${effortOpts}</select>
            </div>
          </div>
        `;
      })
      .join("");

    container.querySelectorAll("[data-open-modal]").forEach((el) => {
      el.addEventListener("click", () => openCharacterModal(el.dataset.openModal));
    });
    container.querySelectorAll("[data-remove-member]").forEach((btn) => {
      btn.addEventListener("click", () => removeRoomAgent(btn.dataset.removeMember));
    });
    container.querySelectorAll("select, input").forEach(control => {
      if (!ready) control.disabled = true;
      control.addEventListener("change", () => {
        const { cfgModel, cfgEffort, standby, ondemand } = control.dataset;
        if (standby) saveAgentConfig(standby, { standby: control.checked });
        else if (ondemand) saveAgentConfig(ondemand, { on_demand: control.checked });
        else if (cfgModel) saveAgentConfig(cfgModel, { model: control.value });
        else saveAgentConfig(cfgEffort, { effort: control.value });
      });
    });

    renderTypingBar();
  }

  const workspace = $(".workspace");
  function setHome(home) {
    workspace.classList.toggle("at-home", home);
    $("#tools-toggle").hidden = home;
  }

  $("#choose-room").onclick = () => setDrawer("left");
  $("#home").onclick = () => {
    setDrawer();
    if(state.currentRoomId) textDrafts.set(state.currentRoomId,$("#composer-input").value);
    state.currentRoomId = null;
    closeFind();
    state.roomDetail = null;
    state.liveStream = null;
    const url = new URL(location.href);
    url.searchParams.delete("room");
    url.searchParams.delete("message");
    history.replaceState({}, "", url);
    setHome(true);
    applyMembers(state.defaults || []);
    renderRooms();
    renderAgentCards();
  };

  function renderRooms() {
    const list = $("#room-list");
    $("#room-count").textContent = String(state.rooms.length);
    if (!state.rooms.length) {
      list.innerHTML = '<div class="empty-state-sm">暂无协作房间</div>';
      return;
    }
    list.innerHTML = state.rooms
      .sort((a, b) => (b.pinned_at || 0) - (a.pinned_at || 0))
      .map((r) => {
        const selected = r.id === state.currentRoomId ? "selected" : "";
        const stKey = r.is_running ? "running" : r.status;
        return `
          <div class="room-item ${selected}" data-room-id="${r.id}">
            <div class="room-item-title" title="${escapeHtml(r.title)}">${escapeHtml(r.title)}</div>
            <div class="room-item-meta">
              <span class="badge mode-${r.mode}">${r.mode === "dev" ? "Dev" : (r.mode === "squad" ? "执行群组" : "群聊")}</span>
              <span class="badge st-${stKey}">${statusLabel(stKey)} · ${r.turn_count} 轮</span>
              ${"pinned_at" in r ? `<button class="room-pin" aria-pressed="${!!r.pinned_at}"
                title="${r.pinned_at ? "取消置顶房间" : "置顶房间"}" aria-label="${r.pinned_at ? "取消置顶房间" : "置顶房间"}">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 3l6 6-3 1-4 5v4l-9-9h4l5-4zM10 14l-7 7"/></svg>
              </button>` : ""}
            </div>
          </div>
        `;
      })
      .join("");

    list.querySelectorAll(".room-pin").forEach((button) => {
      button.onclick = async (event) => {
        event.stopPropagation();
        const id = button.closest(".room-item").dataset.roomId;
        const pinned = button.getAttribute("aria-pressed") !== "true";
        try {
          const result = await fetchJson(`/api/rooms/${encodeURIComponent(id)}/pinned?pinned=${pinned}`, { method: "PUT" });
          state.rooms = result.rooms;
          renderRooms();
          if (pinned) list.scrollTop = 0;
        } catch (err) {
          alert(err.message);
        }
      };
    });
    list.querySelectorAll(".room-item").forEach((el) => {
      el.addEventListener("click", () => selectRoom(el.dataset.roomId));
    });
  }

  function renderTypingBar() {
    const bar = $("#typing-bar");
    const states = state.roomDetail?.agent_states || {};
    const active = state.agentList.find((a) => {
      const s = states[a.id]?.status;
      return s === "thinking" || s === "working" || s === "retrying";
    });
    if (!active) {
      bar.classList.add("hidden");
      return;
    }
    const st = states[active.id];
    bar.style.setProperty("--agent-accent", agentColor(active));
    const typingAv = $("#typing-avatar");
    typingAv.src = agentAvatarSrc(active);
    typingAv.className = `typing-avatar ${avatarLogoClass(active)}`.trim();
    $("#typing-name").textContent = `${active.name} · ${active.model} (${active.effort})`;
    $("#typing-detail").textContent = st.detail || agentStatusText(st.status);
    bar.classList.remove("hidden");
  }

  function renderActivities() {
    const list = $("#activity-list");
    const allActs = state.roomDetail?.activities || [];
    const filtered = state.activityFilter === "all" ? allActs : allActs.filter((a) => a.agent_id === state.activityFilter);
    $("#activity-count").textContent = String(filtered.length);

    if (!filtered.length) {
      list.innerHTML = '<div class="empty-state-sm">暂无实时执行记录。当 AI 执行命令、读文件或输出中间结果时会在此滚屏呈现。</div>';
      return;
    }

    const wasNearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 100;
    list.innerHTML = filtered
      .map((act) => {
        const ag = state.agents[act.agent_id];
        const accent = agentColor(ag);
        return `
          <div class="act-card" style="--agent-accent:${accent}">
            <div class="act-head">
              <span class="act-who">${escapeHtml(ag?.name || act.agent_id)}</span>
              <span class="act-kind st-${escapeHtml(act.status || "done")}">${escapeHtml(kindLabel(act.kind))} · ${({done:"完成",error:"失败",running:"开始",unknown:"未确认",cancelled:"取消"})[act.status]||"记录"}</span>
              <span class="act-time">${formatTime(act.created_at)}</span>
            </div>
            <div class="act-title">${escapeHtml(act.title)}</div>
            ${act.detail ? `<div class="act-detail">${escapeHtml(act.status === "error" && act.kind === "system" ? compactError(act.detail) : displayAgentText(act.agent_id, act.detail))}</div>` : ""}
          </div>
        `;
      })
      .join("");

    if (wasNearBottom) {
      list.scrollTop = list.scrollHeight;
    }
  }

  function expandWatch(open) {
    const stream = $("#chat-stream");
    const atBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 24;
    $("#watch-toggle").setAttribute("aria-expanded", String(open));
    $("#watch-body").hidden = !open;
    if (atBottom) stream.scrollTop = stream.scrollHeight;
  }
  $("#watch-toggle").onclick = () => expandWatch($("#watch-body").hidden);

  function renderWatch() {
    const job = state.roomDetail?.watch;
    const panel = $("#job-watch");
    panel.hidden = !job;
    if (!job) {
      delete panel.dataset.token;
      return;
    }
    const paused = job.phase === "paused";
    const claimed = job.phase === "claimed";
    const note = job.note || "";
    const alert = claimed || paused || /不可用|异常|超时|已退出/.test(note)
      || ["stall", "slow", "anomaly"].includes(job.last_event);
    const phase = job.phase + ":" + job.last_event;
    const changed = panel.dataset.token !== job.token;
    const newAlert = alert && (panel.dataset.alert !== "true" || panel.dataset.phase !== phase);
    if (changed) $("#watch-log-wrap").open = false;

    panel.dataset.token = job.token;
    panel.dataset.phase = phase;
    panel.dataset.alert = String(alert);
    $("#watch-status").textContent = paused ? "已暂停" : claimed ? "正在唤醒" : alert ? "请留意" : "监控中";
    // Only shorten the standard heartbeat. Preserve other notes verbatim.
    const heartbeat = note.match(/^运行中 · 已耗时 (.+?) · (?:日志 (.+?)（(.+?)）|(等待日志输出))$/);
    $("#watch-summary").textContent = heartbeat ? heartbeat[1] + " · " + (heartbeat[3] || heartbeat[4]) : "";
    $("#watch-controls").hidden = claimed;
    $("#watch-heading").textContent = [job.host, job.label].filter(Boolean).join("  /  ");
    const detail = $("#watch-detail");
    detail.hidden = !!heartbeat || !note;
    detail.textContent = heartbeat ? "" : note;

    const metrics = [];
    if (!paused && !claimed) {
      const next = job.next_check > Date.now() / 1000 ? formatTime(job.next_check) : "即将检查";
      metrics.push(["下次检查", next]);
    }
    if (heartbeat?.[2]) metrics.push(["日志大小", heartbeat[2]]);
    if (!paused && !claimed) {
      if (job.stall_after > 0) metrics.push(["静默告警", Math.round(job.stall_after / 60) + " 分钟"]);
      if (job.expected_after > 0) metrics.push(["预计体检", Math.round(job.expected_after / 60) + " 分钟"]);
      if (job.checkup_count > 0) metrics.push(["已体检", job.checkup_count + " 次"]);
      metrics.push(["事件唤醒", state.agents[job.agent]?.name || job.agent]);
    }
    if (heartbeat) {
      metrics.unshift(["已耗时", heartbeat[1], true], ["日志状态", heartbeat[3] || heartbeat[4], true]);
    }
    $("#watch-metrics").replaceChildren(...metrics.map(([label, value, compactOnly]) => {
      const pair = document.createElement("div");
      const term = document.createElement("dt");
      const description = document.createElement("dd");
      if (compactOnly) pair.className = "watch-compact";
      term.textContent = label;
      description.textContent = value;
      pair.append(term, description);
      return pair;
    }));
    $("#watch-toggle").title = paused || claimed ? "监控详情" : "等待期间可随时插话，监控自动保留";
    panel.title = `任务 ${job.token} · 开始于 ${new Date(job.created * 1000).toLocaleString()}`;
    const logWrap = $("#watch-log-wrap");
    const logTail = $("#watch-log-tail");
    if (logWrap && logTail) {
      const tailText = (job.last_tail || "").trim();
      logWrap.hidden = !tailText;
      if (tailText) logTail.textContent = tailText;
    }
    for (const button of panel.querySelectorAll("[data-watch]")) {
      const action = button.dataset.watch;
      button.hidden = claimed || (action !== "cancel" && (paused ? action !== "resume" : action === "resume"));
      button.disabled = !!state.roomDetail.is_running;
    }
    if (changed || newAlert) expandWatch(alert);
  }

  $("#job-watch").onclick = async event => {
    const action = event.target.closest("[data-watch]")?.dataset.watch;
    const job = state.roomDetail?.watch;
    if (!action || !job || job.room_id !== state.currentRoomId) return;
    if (action === "cancel" && !confirm("取消自动检查和唤醒？外部任务会继续运行。")) return;
    try {
      await fetchJson(`/api/rooms/${encodeURIComponent(job.room_id)}/watch/${job.token}/${action}`, { method: "POST" });
    } catch (err) {
      alert(err.message);
    }
    if (state.currentRoomId === job.room_id) await selectRoom(job.room_id);
  };

  function updateRunnerButtons() {
    const running = Boolean(state.roomDetail?.is_running);
    const hasRoom = Boolean(state.currentRoomId);
    const watch = state.roomDetail?.watch;
    const claiming = watch?.phase === "claimed";
    const btn = $("#btn-continue");
    renderWatch();
    btn.disabled = sending || !hasRoom || running || claiming;
    if (running) {
      btn.textContent = "运行中…";
    } else if (watch) {
      btn.textContent = state.runMode === "direct" ? "插话提问" : "插话推进";
    } else {
      btn.textContent = state.runMode === "direct" ? "发送" : "自动推进";
    }
    if (running) {
      $("#btn-stop").classList.remove("hidden");
    } else {
      $("#btn-stop").classList.add("hidden");
    }
  }

  // Preserve author alignment. Infer only columns containing numbers and common units.
  function alignNumericColumns(container) {
    const number = /^[+−-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?(?:\s*(?:%|ms|s|min|h|mm|cm|m|km|[kmgt]?i?b|fps|倍|秒|次))?$/i;
    for (const table of container.querySelectorAll(".md-table-wrap table")) {
      const rows = Array.from(table.tBodies[0]?.rows || []);
      if (!rows.length) continue;
      for (const header of table.tHead?.rows[0]?.cells || []) {
        if (header.style.textAlign || header.matches(".md-left, .md-right, .md-center")) continue;
        const cells = rows.map(row => row.cells[header.cellIndex]);
        if (cells.every(cell => cell && number.test(cell.textContent.trim()))) {
          header.classList.add("md-right");
          for (const cell of cells) cell.classList.add("md-right");
        }
      }
    }
  }

  function renderLiveStreamBubble() {
    const stream = $("#chat-stream");
    if (!stream) return;
    const existing = stream.querySelector("#live-stream-row");
    const ls = state.liveStream;
    if (!ls || !ls.agent_id) {
      if (existing) existing.remove();
      return;
    }
    const agent = state.agents[ls.agent_id];
    const color = agentColor(agent);
    const bodyHtml = ls.text
      ? renderMarkdown(displayAgentText(ls.agent_id, ls.text))
      : '<p style="color:var(--text-muted)">正在思考与执行任务，中间结果将实时同步到这里…</p>';
    const noteHtml = ls.step_note ? `<div class="live-step-note">⚡ ${escapeHtml(displayAgentText(ls.agent_id, ls.step_note))}</div>` : "";
    const html = `
      <img class="msg-avatar ${avatarLogoClass(agent)}" src="${agentAvatarSrc(agent)}" alt="${escapeHtml(ls.agent_id)}" />
      <div class="msg-body">
        <div class="msg-meta">
          <span class="msg-sender">${escapeHtml(agent?.name || ls.agent_id)}</span>
          <span class="live-pill">实时执行中</span>
        </div>
        <div class="msg-bubble md-body">${bodyHtml}${noteHtml}</div>
      </div>
    `;
    const wasNearBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 110;
    if (existing) {
      existing.style.setProperty("--sender-color", color);
      existing.innerHTML = html;
    } else {
      const row = document.createElement("div");
      row.id = "live-stream-row";
      row.className = "msg-row live-streaming";
      row.style.setProperty("--sender-color", color);
      row.innerHTML = html;
      stream.appendChild(row);
    }
    alignNumericColumns(existing || stream.lastElementChild);
    if (wasNearBottom) {
      stream.scrollTop = stream.scrollHeight;
    }
  }

  const announcementDialog = $("#announcement-dialog");
  const announcementText = $("#announcement-text");
  let draft;

  const readAnnouncements = new Map();
  function announcementKey() {
    return "harnest.announcement." + state.roomDetail.room.id;
  }
  function renderAnnouncement() {
    const announcement = state.roomDetail?.announcement;
    const button = $("#announcement-open");
    button.hidden = !announcement;
    let unread = Boolean(announcement?.text);
    if (unread) {
      const key = announcementKey();
      let revision = readAnnouncements.get(key);
      try { revision = localStorage.getItem(key) || revision; } catch {}
      unread = revision !== String(announcement.revision);
    }
    button.classList.toggle("unread", unread);
    button.title = unread ? "未读群公告" : announcement?.text ? "群公告" : "发布群公告";
    button.setAttribute("aria-label", button.title);
    $("#announcement-strip").hidden = !unread;
    $("#announcement-preview").textContent = "群公告 · " + (announcement?.text || "");
  }
  function markAnnouncementRead() {
    if (!state.roomDetail?.announcement?.text) return;
    const key = announcementKey();
    const revision = String(state.roomDetail.announcement.revision);
    readAnnouncements.set(key, revision);
    try { localStorage.setItem(key, revision); } catch {}
    renderAnnouncement();
  }

  function applyAnnouncement(roomId, announcement) {
    const detail = state.roomDetail;
    if (detail?.room.id !== roomId || announcement.revision <= detail.announcement.revision) return;
    detail.announcement = announcement;
    renderAnnouncement();
    if (announcementDialog.open && draft.roomId === roomId && draft.revision < announcement.revision) {
      if (!draft.editing && !draft.saving) openAnnouncement();
      else if (!draft.saving) {
        $("#announcement-error").textContent = "公告已在其他窗口更新，请复制草稿后重新打开。";
        $("#announcement-save").disabled = true;
      }
    }
  }

  async function syncAnnouncement() {
    const detail = state.roomDetail;
    if (!detail?.announcement) return;
    const id = detail.room.id;
    try {
      applyAnnouncement(id, await fetchJson(`/api/rooms/${encodeURIComponent(id)}/announcement`));
    } catch (error) {
      console.warn("Could not refresh announcement", error);
    }
  }

  function updateAnnouncementCount() {
    const size = Array.from(announcementText.value.trim()).length;
    $("#announcement-count").textContent = `${size} / ${draft.limit}`;
    $("#announcement-save").disabled = draft.saving || !size || size > draft.limit ||
      draft.revision !== state.roomDetail.announcement.revision;
  }

  function openAnnouncement(edit = false) {
    const { room, announcement, announcement_limit: limit } = state.roomDetail;
    const { text, updated_at, revision } = announcement;
    const editing = edit || !text;
    draft = { roomId: room.id, revision, limit, editing, saving: false };
    $("#announcement-title").textContent = !text ? "发布群公告" : editing ? "编辑群公告" : "群公告";
    $("#announcement-meta").textContent = text
      ? `第 ${revision} 版 · ${new Date(updated_at * 1000).toLocaleString("zh-CN")} 更新`
      : room.title;
    $("#announcement-body").hidden = editing;
    $("#announcement-body").textContent = text || "";
    announcementText.hidden = !editing;
    announcementText.value = text || "";
    $("#announcement-count").hidden = !editing;
    $("#announcement-error").textContent = "";
    $("#announcement-remove").hidden = editing;
    $("#announcement-edit").hidden = editing;
    $("#announcement-remove").disabled = false;
    $("#announcement-save").hidden = !editing;
    $("#announcement-save").textContent = text ? "发布更新" : "发布公告";
    updateAnnouncementCount();
    if (!announcementDialog.open) announcementDialog.showModal();
    if (editing) announcementText.focus();
  }

  async function saveAnnouncement(remove) {
    if (draft.saving || (remove && !confirm("撤回群公告？从下一轮起，AI 会收到公告已撤回的提示。"))) return;
    const pending = draft;
    pending.saving = true;
    $("#announcement-save").disabled = $("#announcement-remove").disabled = true;
    try {
      const announcement = await fetchJson(`/api/rooms/${encodeURIComponent(pending.roomId)}/announcement`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: remove ? null : announcementText.value.trim(), revision: pending.revision }),
      });
      applyAnnouncement(pending.roomId, announcement);
      if (pending === draft) {
        if (pending.roomId === state.currentRoomId && state.roomDetail.announcement.revision === announcement.revision) {
          markAnnouncementRead();
        }
        announcementDialog.close();
      }
    } catch (err) {
      if (pending === draft) {
        pending.saving = false;
        $("#announcement-error").textContent = err.message;
        $("#announcement-remove").disabled = false;
        updateAnnouncementCount();
      }
      syncAnnouncement();
    }
  }

  $("#announcement-dismiss").onclick = markAnnouncementRead;
  $("#announcement-open").onclick = $("#announcement-preview").onclick = () => {
    markAnnouncementRead();
    openAnnouncement();
  };
  $("#announcement-close").onclick = () => announcementDialog.close();
  $("#announcement-edit").onclick = () => openAnnouncement(true);
  $("#announcement-remove").onclick = () => saveAnnouncement(true);
  announcementText.oninput = updateAnnouncementCount;
  $("#announcement-form").onsubmit = (event) => {
    event.preventDefault();
    if (draft.editing) saveAnnouncement(false);
  };

  const roomDetails = $("#room-details");
  function positionRoomDetails() {
    const rect = $("#room-info").getBoundingClientRect();
    roomDetails.style.left = Math.max(8, Math.min(rect.left, innerWidth - roomDetails.offsetWidth - 8)) + "px";
    roomDetails.style.top = rect.bottom + 6 + "px";
  }
  roomDetails.ontoggle = positionRoomDetails;
  window.addEventListener("resize", () => {
    if (roomDetails.matches(":popover-open")) positionRoomDetails();
  });

  const journal = $("#worklog-dialog");
  $("#worklog-open").onclick = () => journal.showModal();
  $("#worklog-close").onclick = () => journal.close();

  function isSubstantiveGoal(text) {
    const cleaned = (text || "")
      .replace(/@[a-zA-Z0-9_-]+/g, "")
      .replace(/[^\p{L}\p{N}]+/gu, "")
      .toLowerCase();
    return Boolean(cleaned) && !["继续", "继续推进", "推进", "开始", "好", "好的", "ok", "go", "continue", "resume"].includes(cleaned);
  }

  function renderWorklog(room, messages) {
    $("#room-turns").textContent = room.turn_count;
    $("#worklog-open").title = `工作记录 · 累计 ${room.turn_count} 轮`;
    $("#worklog-open").setAttribute("aria-label", $("#worklog-open").title);
    const records = messages.filter(m => m.meta?.step || m.meta?.goal || m.meta?.wake || m.meta?.stop_reason);
    const goal = messages.filter(m => (m.meta?.goal || m.sender === "human") && isSubstantiveGoal(m.content)).at(-1);
    const latest = records.at(-1);
    const summary = $("#goal-summary");
    summary.hidden = !latest;
    const last = latest?.meta.step;
    const text = last?.action === "advance" ? `交给 ${last.to} · ${last.next}`
      : last?.finding || latest?.content || "";
    summary.textContent = latest === goal ? "目标 · " + text : "最近记录 · " + text;
    const labels = { advance: "推进", done: "完成", blocked: "需要决策", idle: "暂无下一步",
                     stalled: "进展停滞", wait: "等待实验" };
    const list = $("#worklog-list");
    const entries = records.reverse().map(m => {
      const step = m.meta.step;
      const label = step ? `${state.agents[m.sender]?.name || m.sender} · ${labels[step.action] || step.action}`
        : m.meta.goal ? "目标" : m.meta.wake ? "实验返回" : "自动停止";
      const row = document.createElement("article");
      const parts = [step?.finding || m.content];
      if (step?.evidence) parts.push("依据 · " + step.evidence);
      if (step?.acceptance) parts.push("验收 · " + step.acceptance);
      if (step?.action === "advance") parts.push(`下一步 · ${step.to} · ${step.next}`);
      if (step?.reason) parts.push(step.reason);
      const title = document.createElement("strong");
      title.textContent = label + " · " + new Date(m.created_at * 1000).toLocaleString();
      row.append(title, document.createTextNode(parts.join("\n")));
      return row;
    });
    list.replaceChildren(...entries);
    if (!records.length) list.textContent = "自动推进开始后，这里会记录目标、发现、依据和下一步。";
    else if (goal && goal !== latest) {
      const heading = document.createElement("p");
      heading.textContent = "最近目标 · " + goal.content;
      list.prepend(heading);
    }
  }

  const chat = $("#chat-stream");
  const jump = $("#jump-end");

  function setJumpUnread(unread) {
    if (jump.hasAttribute("data-unread") === unread) return;
    jump.toggleAttribute("data-unread", unread);
    jump.title = unread ? "有新消息，跳到最新消息" : "跳到最新消息";
    jump.setAttribute("aria-label", jump.title);
  }

  function updateJumpButton() {
    const atEnd = chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 90;
    if (jump.hidden !== atEnd) jump.hidden = atEnd;
    if (atEnd) setJumpUnread(false);
  }

  new ResizeObserver(updateJumpButton).observe(chat);
  const findBar = $("#find-bar");
  const replies = new Map(),
    textDrafts = new Map();
  const byId = (id) => state.roomDetail?.messages.find((m) => m.id === Number(id));
  const rowOf = (id) => chat.querySelector('[data-message="' + Number(id) + '"]');
  const speaker = (m) => (m.sender === "human" ? "你" : state.agents[m.sender]?.name || m.sender);
  const summary = (m) => (m.excerpt || m.text || m.content || "图片").replace(/\s+/g, " ").slice(0, 200);
  function renderReply() {
    const reply = replies.get(state.currentRoomId);
    $("#reply-preview").hidden = !reply;
    $("#reply-preview span").textContent = reply ? speaker(reply) + " · " + summary(reply) : "";
  }
  function replyTo(m, excerpt = "") {
    if (!m || chat.dataset.room !== state.currentRoomId) return;
    if (!state.roomDetail?.chat_v2) return alert("后端更新待生效，暂不能使用引用。");
    replies.set(state.currentRoomId, {
      id: m.id,
      sender: m.sender,
      content: m.content,
      excerpt: excerpt.slice(0, 4000),
    });
    renderReply();
    $("#composer-input").focus();
  }
  $("#reply-preview button").onclick = () => {
    replies.delete(state.currentRoomId);
    renderReply();
  };
  const ask = $("#ask-selection");
  document.addEventListener("selectionchange", () => {
    const sel = getSelection();
    const row = sel?.anchorNode?.parentElement?.closest(".msg-row[data-message]:not(.sender-system)");
    ask.hidden = !row || !row.contains(sel.focusNode) || sel.isCollapsed || !sel.toString().trim();
    if (ask.hidden) return;
    const rect = sel.getRangeAt(0).getBoundingClientRect();
    ask.style.left = Math.min(innerWidth - 96, Math.max(0, rect.left)) + "px";
    ask.style.top = Math.max(4, rect.top - 38) + "px";
    let text = sel.toString();
    const code = sel.anchorNode.parentElement.closest("pre code");
    if (code && code.contains(sel.focusNode)) {
      const prefix = document.createRange();
      prefix.selectNodeContents(code);
      prefix.setEnd(sel.getRangeAt(0).startContainer, sel.getRangeAt(0).startOffset);
      text = "第 " + prefix.toString().split("\n").length + " 行起 · " + text;
    }
    ask.onclick = () => {
      replyTo(byId(row.dataset.message), text);
      ask.hidden = true;
    };
  });
  ask.onmousedown = (e) => e.preventDefault();

  function messageActions(row, m) {
    const body = row.querySelector(".msg-body");
    if (!body) return;
    const favKey = "harnest:star:" + chat.dataset.room + ":" + m.id;
    row.classList.toggle("starred", !!localStorage.getItem(favKey));
    const bubble = body.querySelector(".msg-bubble");
    if (m.meta?.quote) {
      const quote = document.createElement("button");
      quote.className = "quote-link";
      quote.textContent = speaker(m.meta.quote) + " · " + summary(m.meta.quote);
      quote.onclick = () => jumpTo(m.meta.quote.id);
      bubble.prepend(quote);
    }
    const toolbar = document.createElement("div");
    toolbar.className = "msg-actions";
    function add(label, action) {
      const b = document.createElement("button");
      b.className = "read-action";
      b.textContent = label;
      b.onclick = () => action(b);
      toolbar.append(b);
    }
    if (m.content.length > 1800 || m.content.split("\n").length > 35) {
      add("折叠正文", (b) => {
        bubble.classList.toggle("compact");
        b.textContent = bubble.classList.contains("compact") ? "展开正文" : "折叠正文";
        if (row.getBoundingClientRect().top < 0) row.scrollIntoView();
      });
    }
    add("引用", () => replyTo(m));
    add("复制", (b) => {
      const copy = bubble.cloneNode(true);
      copy.querySelectorAll("details,header,.gutter,.reuse-image,.katex-html").forEach((n) => n.remove());
      copy
        .querySelectorAll(".katex")
        .forEach((n) => n.replaceWith(n.querySelector("annotation")?.textContent || ""));
      copy.querySelectorAll("p,li,tr,pre,h1,h2,h3,h4,h5,h6,br").forEach((n) => n.after("\n"));
      copy.querySelectorAll("td,th").forEach((n) => n.after("\t"));
      copyText(copy.textContent.trim() || m.content, b);
    });
    add("⋯", (b) => {
      const menu = $("#message-menu");
      menu.replaceChildren();
      function item(label, fn) {
        const button = document.createElement("button");
        button.textContent = label;
        button.onclick = () => {
          menu.hidePopover();
          fn();
        };
        menu.append(button);
      }
      item(row.classList.contains("starred") ? "取消收藏" : "收藏消息", () => {
        if (row.classList.toggle("starred")) localStorage.setItem(favKey, "1");
        else localStorage.removeItem(favKey);
        if (!findBar.hidden) find(0, false);
      });
      item("复制 Markdown", () => copyText(m.display_content ?? m.content, b));
      item("复制消息链接", () =>
        copyText(location.origin + "/?room=" + encodeURIComponent(chat.dataset.room) + "&message=" + m.id, b),
      );
      item("从此处分叉", async () => {
        if (!state.roomDetail?.chat_v2) return alert("后端更新待生效，暂不能分叉。");
        if (
          !confirm(
            "复制到此处的消息、当前成员设置和公告，创建独立讨论房间？新房间沿用项目目录，不继承 AI 会话或后台任务。",
          )
        )
          return;
        try {
          const room = await fetchJson(
            "/api/rooms/" + encodeURIComponent(chat.dataset.room) + "/messages/" + m.id + "/fork",
            { method: "POST" },
          );
          state.rooms = (await fetchJson("/api/rooms")).rooms;
          await selectRoom(room.id);
        } catch (error) {
          alert(error.message);
        }
      });
      const r = b.getBoundingClientRect();
      menu.style.left = Math.max(4, Math.min(r.left, innerWidth - 170)) + "px";
      menu.style.top = Math.max(4, Math.min(r.bottom, innerHeight - 176)) + "px";
      menu.showPopover();
    });
    toolbar.lastChild.setAttribute("aria-label", "更多消息操作");
    body.querySelector(".msg-meta").append(toolbar);
  }

  let hits = [],
    hit = -1;
  function highlightRow(id) {
    chat.querySelector(".located")?.classList.remove("located");
    const row = rowOf(id);
    if (row) {
      row.classList.add("located");
      row.scrollIntoView({ block: "center" });
    }
  }
  function jumpTo(id) {
    closeFind();
    highlightRow(id);
  }
  function find(delta = 0, scroll = true) {
    const term = $("#find-input").value.trim().toLowerCase(),
      who = $("#find-who").value;
    const rows = new Map([...chat.querySelectorAll("[data-message]")].map((r) => [Number(r.dataset.message), r]));
    hits = [];
    for (const m of state.roomDetail.messages) {
      const row = rows.get(m.id);
      if (!row) continue;
      row.hidden = who === "starred" ? !row.classList.contains("starred") : !!who && m.sender !== who;
      if (!row.hidden && m.content.toLowerCase().includes(term)) hits.push(m.id);
    }
    hit = hits.length ? (hit + delta + hits.length) % hits.length : -1;
    $("#find-count").textContent = term ? hit + 1 + " / " + hits.length : hits.length + " 条";
    if (scroll && hit >= 0) highlightRow(hits[hit]);
    else if (!hits.length) chat.querySelector(".located")?.classList.remove("located");
  }
  function closeFind() {
    findBar.hidden = true;
    $("#find-input").value = $("#find-who").value = "";
    chat.querySelectorAll("[data-message][hidden]").forEach((row) => (row.hidden = false));
    chat.querySelector(".located")?.classList.remove("located");
  }
  $("#find-open").onclick = () => {
    findBar.hidden = false;
    $("#find-input").focus();
    find(0, false);
  };
  $("#find-input").oninput = $("#find-who").onchange = () => {
    hit = -1;
    find();
  };
  $("#find-prev").onclick = () => find(-1);
  $("#find-next").onclick = () => find(1);
  $("#find-close").onclick = closeFind;
  findBar.onkeydown = (e) => {
    if (e.key === "Enter") find(e.shiftKey ? -1 : 1);
    if (e.key === "Escape") closeFind();
  };
  $("#export-chat").onclick = () => {
    const detail = state.roomDetail;
    const text = [
      "# " + detail.room.title,
      ...detail.messages.map((m) => {
        const quote = m.meta?.quote;
        const refs = (m.meta?.images || []).map(
          (name) => "![图片](" + location.origin + "/api/rooms/" + detail.room.id + "/images/" + name + ")",
        );
        return (
          "## " +
          speaker(m) +
          " · " +
          new Date(m.created_at * 1000).toLocaleString() +
          "\n\n" +
          (quote ? "> " + speaker(quote) + " · " + summary(quote) + "\n\n" : "") +
          (m.display_content ?? m.content) +
          "\n" +
          refs.join("\n")
        );
      }),
    ].join("\n\n");
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([text], { type: "text/markdown" }));
    link.download = detail.room.id + ".md";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 3000);
  };

  const readKey = (id) => "harnest:read:" + id;
  function updatePosition() {
    const detail = state.roomDetail;
    if (!detail || detail.room.id !== chat.dataset.room || !findBar.hidden) return;
    updateJumpButton();
    if (jump.hidden && !document.hidden && detail.messages.length) {
      localStorage.setItem(readKey(detail.room.id), detail.messages.at(-1).id);
    }
  }
  function restorePosition(detail, target) {
    setJumpUnread(false);
    const previous = Number(localStorage.getItem(readKey(detail.room.id)));
    chat.querySelectorAll(".unread").forEach((n) => n.classList.remove("unread"));
    const unread = previous && detail.messages.find((m) => m.id > previous);
    if (unread) rowOf(unread.id)?.classList.add("unread");
    if (target && rowOf(target)) jumpTo(target);
    else if (unread) rowOf(unread.id)?.scrollIntoView({ block: "start" });
    else chat.scrollTop = chat.scrollHeight;
    updatePosition();
  }
  jump.onclick = () => {
    closeFind();
    chat.scrollTop = chat.scrollHeight;
    updatePosition();
  };
  chat.addEventListener(
    "scroll",
    () => {
      ask.hidden = true;
      updatePosition();
    },
    { passive: true },
  );
  document.addEventListener("visibilitychange", updatePosition);

  function turnSummary(meta = {}, sender) {
    let html = "";
    if (meta.progress?.length) {
      html +=
        '<details class="trace-details"><summary>阶段汇报 · ' +
        meta.progress.length +
        "</summary>" +
        meta.progress.map((t) => renderMarkdown(displayAgentText(sender, t))).join("") +
        "</details>";
    }
    const usage = meta.usage || {};
    const isTurn = usage.scope === "turn";
    const inTok = usage.input_tokens ?? usage.inputTokens;
    const outTok = usage.output_tokens ?? usage.outputTokens;
    const cacheRead = usage.cached_input_tokens ?? usage.cache_read_input_tokens ?? usage.cache_read_tokens;
    const cacheWrite = usage.cache_creation_input_tokens ?? usage.cache_write_input_tokens ?? usage.cache_write_tokens;
    const reasonTok = usage.reasoning_output_tokens ?? usage.thinking_tokens ?? usage.reasoning_tokens;
    const stats = [];
    if (typeof inTok === "number") stats.push((isTurn ? "新输入 " : "输入 ") + inTok.toLocaleString());
    if (typeof cacheRead === "number" && (!isTurn || cacheRead > 0)) {
      let hitNote = "";
      if (isTurn && typeof inTok === "number") {
        const denom = inTok + cacheRead + (typeof cacheWrite === "number" ? cacheWrite : 0);
        if (denom > 0) hitNote = ` (${Math.round((cacheRead / denom) * 100)}% 命中)`;
      }
      stats.push("缓存读取 " + cacheRead.toLocaleString() + hitNote);
    }
    if (typeof cacheWrite === "number" && (!isTurn || cacheWrite > 0)) stats.push("缓存写入 " + cacheWrite.toLocaleString());
    if (typeof outTok === "number") stats.push("输出 " + outTok.toLocaleString());
    if (typeof reasonTok === "number" && (!isTurn || reasonTok > 0)) stats.push("推理 " + reasonTok.toLocaleString());
    if (stats.length)
      html +=
        `<details class="trace-details"><summary>${isTurn ? "本轮 Token" : "Token 用量"}</summary>` +
        stats.join(" · ") +
        "</details>";
    if (meta.tools?.length) {
      const status = { done: "完成", error: "失败", unknown: "未确认", running: "进行中", cancelled: "取消" };
      html +=
        '<details class="trace-details"><summary>工具记录 · ' +
        meta.tools.length +
        "</summary>" +
        meta.tools
          .map((t) => "<div>" + (status[t.status] || "未确认") + " · " + escapeHtml(t.title) + "</div>")
          .join("") +
        "</details>";
    }
    return html;
  }

  function renderRoomDetail() {
    const detail = state.roomDetail;
    if (!detail) return;
    const { room, messages, tasks, leases, worktrees } = detail;

    $("#room-title").textContent = room.title;
    $("#room-full-title").textContent = room.title;
    $("#room-info").title = room.title + " · 房间详情";
    const modeBadge = $("#room-mode-badge");
    modeBadge.className = `badge mode-${room.mode}`;
    modeBadge.textContent = room.mode === "dev" ? "Git Worktree" : (room.mode === "squad" ? "多 AI 执行群组" : "群聊");

    const stKey = detail.is_running ? "running" : room.status;
    const stBadge = $("#room-status-badge");
    stBadge.className = `badge st-${stKey}`;
    stBadge.textContent = statusLabel(stKey);
    $("#room-state").textContent = stBadge.textContent;

    const totalCost = messages.reduce((acc, m) => acc + (!m.meta?.inherited && typeof m.meta?.cost_usd === "number" ? m.meta.cost_usd : 0), 0);
    const costBadge = $("#room-cost-badge");
    if (totalCost > 0) {
      costBadge.textContent = `Claude API $${totalCost.toFixed(3)}`;
      costBadge.classList.remove("hidden");
    } else {
      costBadge.classList.add("hidden");
    }

    const repoNote = room.repo_path ? ` · ${room.repo_path}` : "";
    $("#room-meta").textContent = `ID: ${room.id}${repoNote}`;

    $("#room-meta").title = $("#room-meta").textContent;
    renderWorklog(room, messages);

    const stream = $("#chat-stream");
    const wasNearBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 90;
    const fresh = document.createDocumentFragment();
    const previous = [...stream.querySelectorAll(":scope > [data-message]")];
    const reuse = stream.dataset.room === room.id && previous.length <= messages.length &&
      previous.every((node,i) => node.dataset.message === String(messages[i].id));
    if (!reuse) stream.replaceChildren();
    stream.dataset.room = room.id;
    function messageHtml(m) {
      if (m.sender === "system") {
        return `<div class="msg-row sender-system">${systemMessage(m.content)}</div>`;
      }
      const agent = state.agents[m.sender];
      if (m.sender === "human") {
        return `
                <div class="msg-row sender-human">
                  <div class="msg-avatar-fallback">你</div>
                  <div class="msg-body">
                    <div class="msg-meta">
                      <span class="msg-sender">人类指令</span>
                      <span class="msg-time">${formatTime(m.created_at)}</span>
                    </div>
                    <div class="msg-bubble md-body">${imageGallery(m.meta?.images)}${renderMarkdown(m.display_content ?? m.content, m.id)}</div>
                  </div>
                </div>
              `;
      }
      const color = agentColor(agent);
      const tagsHtml = (m.tags || [])
        .map((t) => `<span class="tag-chip tag-${escapeHtml(t)}">[${escapeHtml(t)}]</span>`)
        .join("");
      const elapsed = m.elapsed_s != null ? `${m.elapsed_s}s` : "";
      const modelInfo = m.meta?.model ? ` · ${m.meta.model}${m.meta?.effort ? ` (${m.meta.effort})` : ""}` : "";
      const costInfo = typeof m.meta?.cost_usd === "number" ? ` · $${m.meta.cost_usd.toFixed(3)}` : "";
      const trace = Array.isArray(m.meta?.trace) ? m.meta.trace : [];
      const traceHtml = trace.length
        ? `<details class="trace-details"><summary>执行轨迹（${m.meta.tools ? "" : "最近 "}${trace.length} 条）</summary><div class="trace-list">${trace
            .map((t) => `<div>• ${escapeHtml(t)}</div>`)
            .join("")}</div></details>`
        : "";
      return `
              <div class="msg-row" style="--sender-color:${color}">
                <img class="msg-avatar ${avatarLogoClass(agent)}" src="${agentAvatarSrc(agent)}" alt="${escapeHtml(m.sender)}" data-agent-id="${escapeHtml(m.sender)}" />
                <div class="msg-body">
                  <div class="msg-meta">
                    <span class="msg-sender">${escapeHtml(agent?.name || m.sender)}</span>
                    ${tagsHtml}
                    <span class="msg-time">${formatTime(m.created_at)}${elapsed ? ` · ${elapsed}` : ""}${escapeHtml(modelInfo)}${escapeHtml(costInfo)}</span>
                  </div>
                  <div class="msg-bubble md-body">${imageGallery(m.meta?.native_images)}${renderMarkdown(displayAgentText(m.sender, m.display_content ?? m.content), m.id)}${m.meta?.image_inputs?.length ? `<details class="vision-info"><summary>已向 CLI 传入 ${m.meta.image_inputs.length} 张图片${m.meta.image_omitted ? " · 另有 " + m.meta.image_omitted + " 张未传入" : ""}</summary>${imageGallery(m.meta.image_inputs)}</details>` : ""}${traceHtml}${turnSummary(m.meta, m.sender)}</div>
                </div>
              </div>
            `;
    }
    for (const m of messages.slice(reuse ? previous.length : 0)) {
      const template = document.createElement("template");
      template.innerHTML = messageHtml(m).trim();
      const row = template.content.firstElementChild;
      row.dataset.message = m.id;
      row.id = "msg-" + m.id;
      messageActions(row, m);
      fileCards(row, m);
      fresh.append(row);
    }

    alignNumericColumns(fresh);
    renderAnnouncement();
    fresh.querySelectorAll(".md-image, .image-gallery img").forEach(img => {
      const use = document.createElement("button");
      use.className = "reuse-image";
      use.title = "重新加入输入框";
      use.setAttribute("aria-label", use.title);
      use.textContent = "+";
      const wrap = document.createElement("span");
      wrap.className = "image-item";
      const link = img.parentElement;
      link.replaceWith(wrap);
      wrap.append(link, use);
    });
    fresh.querySelectorAll(".msg-avatar[data-agent-id]").forEach((img) => {
      img.addEventListener("click", () => openCharacterModal(img.dataset.agentId));
    });
    stream.insertBefore(fresh, stream.querySelector("#live-stream-row"));
    renderLiveStreamBubble();
    if(!findBar.hidden) find(0,false);
    else if (wasNearBottom || messages.length <= 2) {
      stream.scrollTop = stream.scrollHeight;
    }

    else if(reuse && messages.length>previous.length){
      updateJumpButton();
      if (!jump.hidden) setJumpUnread(true);
      if(!chat.querySelector(".unread")) rowOf(messages[previous.length].id)?.classList.add("unread");
    }

    // Tasks
    $("#task-count").textContent = String(tasks.length);
    const taskList = $("#task-list");
    taskList.innerHTML = !tasks.length
      ? '<div class="empty-state-sm">当 AI 声明 <code>[TASK: ...]</code> 时会自动同步到此</div>'
      : tasks
          .map((t) => {
            const owner = state.agents[t.owner];
            return `
              <div class="task-card" style="--agent-accent:${agentColor(owner)}">
                <div class="task-title">${escapeHtml(t.title)}</div>
                <div class="task-meta">
                  <span>负责：${escapeHtml(owner ? owner.name : t.owner || "未认领")}</span>
                  <span class="badge">${escapeHtml(t.status)}</span>
                </div>
              </div>
            `;
          })
          .join("");

    // Leases
    $("#lease-count").textContent = String(leases.length);
    const leaseList = $("#lease-list");
    leaseList.innerHTML = !leases.length
      ? '<div class="empty-state-sm">当前无活跃文件锁（<code>[LEASE: path]</code>）</div>'
      : leases
          .map((l) => {
            const owner = state.agents[l.owner];
            return `
              <div class="lease-item">
                <code>${escapeHtml(l.file_path)}</code>
                <span class="badge" style="--agent-accent:${agentColor(owner)};color:var(--agent-accent)">${escapeHtml(owner?.name || l.owner)}</span>
              </div>
            `;
          })
          .join("");

    // Worktrees
    $("#wt-count").textContent = String((worktrees || []).length);
    const wtList = $("#worktree-list");
    wtList.innerHTML =
      !worktrees || !worktrees.length
        ? '<div class="empty-state-sm">当前房间未挂载三分支 Worktree。</div>'
        : worktrees
            .map((wt) => {
              const agent = state.agents[wt.agent_id];
              const filesCount = (wt.changed_files || []).length;
              return `
                <div class="wt-card" style="--agent-accent:${agentColor(agent)}">
                  <div class="wt-head">
                    <strong>${escapeHtml(agent?.name || wt.agent_id)}</strong>
                    <span class="badge">${filesCount} 改动 · +${wt.commits_ahead} commits</span>
                  </div>
                  <div class="wt-files">
                    <div class="wt-branch">${escapeHtml(wt.branch)}</div>
                    ${filesCount ? `<div style="margin-top:4px">${wt.changed_files.map(escapeHtml).join("<br/>")}</div>` : ""}
                  </div>
                  <div class="diff-box">${highlightDiff(wt.diff_preview)}</div>
                </div>
              `;
            })
            .join("");

    renderActivities();
    renderAgentCards();
    updateRunnerButtons();
  }

  let modalAgentId = null;

  function formatSize(bytes) {
    if (!bytes || bytes <= 0) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function renderMemoryList(checkpoints) {
    const list = $("#modal-memory-list");
    const running = Boolean(state.roomDetail?.is_running);
    $("#mem-save").disabled = running;
    $("#mem-reset").disabled = running;
    if (!checkpoints || !checkpoints.length) {
      list.innerHTML = '<div class="empty-state-sm">暂无存档点。发言后会自动存档，或点击「保存存档点」手动锁定当前记忆。</div>';
      return;
    }
    const kindMap = { manual: "手动", auto: "自动", pre_restore: "回退前备份" };
    const snapMap = { claude_jsonl: "完整快照", codex_jsonl: "完整快照", bridge_only: "记忆桥接", none: "仅元数据" };
    list.innerHTML = checkpoints.map((cp) => {
      const title = cp.label || `第 ${cp.turn_count} 轮`;
      const sizeText = cp.size_bytes ? ` · ${formatSize(cp.size_bytes)}` : "";
      const snapLabel = (snapMap[cp.snapshot_kind] || cp.snapshot_kind) + sizeText;
      const sidShort = cp.session_id ? cp.session_id.slice(0, 8) + "…" : "无会话";
      const timeStr = new Date(cp.created_at * 1000).toLocaleString();
      const dis = running ? "disabled" : "";
      return `
        <article class="memory-item ${cp.pinned ? "is-pinned" : ""}" data-cp-id="${escapeHtml(cp.id)}">
          <div class="memory-item-head">
            <button class="mem-pin" type="button" data-mem-action="pin" data-pinned="${cp.pinned ? "1" : "0"}" title="${cp.pinned ? "取消星标" : "星标保护（不会被自动清理）"}">${cp.pinned ? "★" : "☆"}</button>
            <strong class="memory-item-title" title="${escapeHtml(title)}">${escapeHtml(title)}</strong>
            <span class="badge">${escapeHtml(kindMap[cp.kind] || cp.kind)}</span>
            <span class="badge">${escapeHtml(snapLabel)}</span>
          </div>
          <div class="memory-item-meta">第 ${cp.turn_count} 轮 · 游标 #${cp.cursor_msg_id} · ${escapeHtml(cp.model || "-")} · <span class="mono">${escapeHtml(sidShort)}</span> · ${escapeHtml(timeStr)}</div>
          ${cp.summary ? `<div class="memory-item-summary">${escapeHtml(cp.summary)}</div>` : ""}
          <div class="memory-item-actions">
            <button type="button" class="mem-btn-primary" data-mem-action="fork" ${dis} title="基于此存档生成全新会话 ID，避免原会话 AUP 锁死或污染">分叉恢复</button>
            <button type="button" data-mem-action="restore" ${dis} title="原位回退到该存档点并沿用原会话 ID">原位回退</button>
            <button type="button" class="mem-btn-danger" data-mem-action="delete" ${dis}>删除</button>
          </div>
        </article>
      `;
    }).join("");
  }

  async function loadAgentMemory(agentId) {
    const roomId = state.currentRoomId;
    const section = $("#modal-memory");
    if (!roomId || !agentId) {
      section.hidden = true;
      return;
    }
    section.hidden = false;
    $("#memory-status").textContent = "";
    $("#modal-memory-list").innerHTML = '<div class="empty-state-sm">加载存档中…</div>';
    try {
      const data = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/memory?agent_id=${encodeURIComponent(agentId)}`);
      if (modalAgentId !== agentId || state.currentRoomId !== roomId) return;
      renderMemoryList(data.checkpoints || []);
    } catch (err) {
      $("#modal-memory-list").innerHTML = `<div class="empty-state-sm">加载失败：${escapeHtml(err.message)}</div>`;
    }
  }

  function renderModalKv(agentId) {
    const a = state.agents[agentId];
    if (!a) return;
    const st = state.roomDetail?.agent_states?.[agentId] || {};
    const bridgeTag = st.memory_bridge ? " · 含待注入记忆桥接" : "";
    $("#modal-kv").innerHTML = `
      <div class="kv-row"><div class="kv-label">Harness 与计费</div><div class="kv-val">${escapeHtml(a.harness)}（${escapeHtml(a.auth_mode)}）</div></div>
      <div class="kv-row"><div class="kv-label">当前模型 / 思考模式</div><div class="kv-val mono">${escapeHtml(a.model)} · ${escapeHtml(a.effort)}</div></div>
      <div class="kv-row"><div class="kv-label">当前状态</div><div class="kv-val">${escapeHtml(agentStatusText(st.status || "idle"))} ${st.detail ? `· ${escapeHtml(statusDetail(st))}` : ""}</div></div>
      <div class="kv-row"><div class="kv-label">持久会话 ID</div><div class="kv-val mono">${escapeHtml(st.session_id || "尚未建立会话")}（游标 #${st.cursor_msg_id || 0}${bridgeTag}）</div></div>
    `;
  }

  function openCharacterModal(agentId) {
    const a = state.agents[agentId];
    if (!a) return;
    modalAgentId = agentId;
    showMembers(false);
    const modal = $("#character-modal");
    const showArt = useGijinka(a);
    modal.style.setProperty("--agent-accent", agentColor(a));
    modal.querySelector(".modal-card").classList.toggle("no-art", !showArt);
    $("#modal-character-img").src = showArt ? a.character_url : "";
    const av = $("#modal-avatar-img");
    av.src = agentAvatarSrc(a);
    av.className = `modal-avatar ${avatarLogoClass(a)}`.trim();
    $("#modal-name").textContent = a.name;
    $("#modal-role").textContent = a.role;
    const guideEl = $("#modal-guide");
    if (a.usage_guide || a.docs_url) {
      guideEl.hidden = false;
      const docsLink = a.docs_url
        ? `<a class="docs-ext-link" href="${escapeHtml(a.docs_url)}" target="_blank" rel="noopener noreferrer">官方文档 ↗</a>`
        : "";
      const tip = `配置说明：登录与模型配置请在终端运行 \`${a.binary || a.id}\`（或通过 CC Switch 等工具配置环境变量/本地配置文件）完成；Harnest 默认自动沿用终端配置。`;
      guideEl.innerHTML = `<div class="usage-guide-head"><strong>使用说明与定位</strong>${docsLink}</div>${a.usage_guide ? `<div>${escapeHtml(a.usage_guide)}</div>` : ""}<div class="usage-config-tip">${escapeHtml(tip)}</div>`;
    } else {
      guideEl.hidden = true;
      guideEl.textContent = "";
    }
    $("#edit-role").hidden = !state.currentRoomId;
    $("#edit-role").onclick = () => { closeModal(); openSettings(agentId); };
    renderModalKv(agentId);
    modal.classList.remove("hidden");
    loadAgentMemory(agentId);
  }

  $("#mem-save").onclick = async () => {
    const roomId = state.currentRoomId;
    const agentId = modalAgentId;
    if (!roomId || !agentId) return;
    const label = prompt("为当前存档点命名（留空使用默认轮次名）：", "");
    if (label === null) return;
    const statusEl = $("#memory-status");
    statusEl.textContent = "正在保存完整存档…";
    try {
      const res = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/memory/${encodeURIComponent(agentId)}/checkpoint`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: label.trim(), pinned: true }),
      });
      statusEl.textContent = "已保存并星标保护。";
      renderMemoryList(res.checkpoints || []);
    } catch (err) {
      statusEl.textContent = `保存失败：${err.message}`;
    }
  };

  $("#mem-reset").onclick = async () => {
    const roomId = state.currentRoomId;
    const agentId = modalAgentId;
    if (!roomId || !agentId) return;
    if (!confirm(`重置 ${state.agents[agentId]?.name || agentId} 为新会话？\n重置前会自动为当前记忆保存一个保护点，并附带摘要桥接与最近 6 条消息。`)) return;
    const statusEl = $("#memory-status");
    statusEl.textContent = "正在保留保护点并重置会话…";
    try {
      const res = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/memory/${encodeURIComponent(agentId)}/reset`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rollback_messages: 6, with_bridge: true }),
      });
      if (state.roomDetail?.agent_states && res.state) {
        state.roomDetail.agent_states[agentId] = res.state;
        renderModalKv(agentId);
        renderAgentCards();
      }
      statusEl.textContent = "已重置为新会话（旧记忆已留存保护点）。";
      renderMemoryList(res.checkpoints || []);
    } catch (err) {
      statusEl.textContent = `重置失败：${err.message}`;
    }
  };

  $("#modal-memory-list").onclick = async (event) => {
    const btn = event.target.closest("[data-mem-action]");
    if (!btn) return;
    const item = btn.closest("[data-cp-id]");
    const cpId = item?.dataset.cpId;
    const action = btn.dataset.memAction;
    const roomId = state.currentRoomId;
    const agentId = modalAgentId;
    if (!cpId || !roomId || !agentId) return;
    const statusEl = $("#memory-status");
    try {
      if (action === "pin") {
        const pinned = btn.dataset.pinned !== "1";
        await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/memory/checkpoints/${encodeURIComponent(cpId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pinned }),
        });
        await loadAgentMemory(agentId);
        return;
      }
      if (action === "delete") {
        if (!confirm("确认删除此存档点及其本地快照文件？")) return;
        await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/memory/checkpoints/${encodeURIComponent(cpId)}`, { method: "DELETE" });
        statusEl.textContent = "已删除存档点。";
        await loadAgentMemory(agentId);
        return;
      }
      if (action === "fork" || action === "restore") {
        const tip = action === "fork"
          ? "分叉恢复：基于此存档创建全新会话 ID（不影响原会话文件），并自动保留当前记忆保护点。确定继续？"
          : "原位回退：将覆盖原会话文件回到该时间点，并自动保留当前记忆保护点。确定继续？";
        if (!confirm(tip)) return;
        statusEl.textContent = action === "fork" ? "正在分叉恢复…" : "正在原位回退…";
        const res = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/memory/${encodeURIComponent(agentId)}/restore`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ checkpoint_id: cpId, mode: action }),
        });
        if (state.roomDetail?.agent_states && res.state) {
          state.roomDetail.agent_states[agentId] = res.state;
          renderModalKv(agentId);
          renderAgentCards();
        }
        statusEl.textContent = action === "fork" ? "已分叉恢复为干净新会话。" : "已原位回退至该存档点。";
        renderMemoryList(res.checkpoints || []);
      }
    } catch (err) {
      statusEl.textContent = `操作失败：${err.message}`;
    }
  };

  function closeModal() {
    modalAgentId = null;
    $("#character-modal").classList.add("hidden");
  }

  async function selectRoom(roomId) {
    if(state.roomDetail && state.roomDetail.room.id!==roomId)
      textDrafts.set(state.roomDetail.room.id,$("#composer-input").value);
    state.currentRoomId = roomId;
    renderAgentCards();
    renderRooms();
    try {
      const detail = await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}`);
      if (roomId !== state.currentRoomId) return;
      if (announcementDialog.open && draft.roomId !== roomId) announcementDialog.close();
      const changedRoom = state.roomDetail?.room.id !== roomId;
      if (changedRoom) {
        closeFind();
        if(reader.open) reader.close();
        $("#composer-input").value=textDrafts.get(roomId)||"";
        renderReply();
        journal.close();
        state.liveStream = null;
        $("#ctrl-allow-edits").checked = localStorage.getItem("harnest:read-only") === "no";
        setRunMode(localStorage.getItem("harnest:mode:" + roomId) === "auto" ? "auto" : "direct");
      }
      detail.chat_v2=!!detail.chat_v2;
      state.roomDetail = detail;
      state.liveStream = detail.live_stream || null;
      renderDraftImages();
      setHome(false);
      syncAnnouncement();
      if (state.roomDetail.agents) {
        state.agentList = state.roomDetail.agents;
        state.agents = Object.fromEntries(state.agentList.map((a) => [a.id, a]));
      }
      renderRoomDetail();

      const url = new URL(window.location.href);
      const target=url.searchParams.get("room")===roomId ? url.searchParams.get("message") : null;
      if(!target) url.searchParams.delete("message");
      url.searchParams.set("room", roomId);
      if(changedRoom) restorePosition(detail,target);
      window.history.replaceState({}, "", url);
    } catch (err) {
      console.error("Failed to load room", err);
      if(state.currentRoomId===roomId){
        state.currentRoomId=state.roomDetail?.room.id||null;
        setHome(!state.currentRoomId);
        renderRooms();
      }
    }
  }

  function updateRosterBadge(unlocked, total) {
    const el = $("#roster-count");
    if (el && typeof unlocked === "number" && typeof total === "number") {
      el.textContent = `${unlocked}/${total}`;
    }
  }

  async function loadAll() {
    const [agentsRes, roomsRes] = await Promise.all([fetchJson("/api/agents"), fetchJson("/api/rooms")]);
    state.defaults = agentsRes.agents || [];
    state.defaultRepoPath = agentsRes.default_repo_path || "";
    updateRosterBadge(agentsRes.unlocked_count, agentsRes.total_count);
    if (!state.currentRoomId) applyMembers(state.defaults);
    state.rooms = roomsRes.rooms || [];

    renderAgentCards();
    renderRooms();

    const target = state.currentRoomId || new URLSearchParams(window.location.search).get("room");
    if (target && /^room-[a-z0-9-]+$/i.test(target)) {
      await selectRoom(target);
    } else {
      setHome(true);
    }
    updateRunnerButtons();
  }

  const onDemandMenu = $("#on-demand-menu");
  if (onDemandMenu) {
    onDemandMenu.ontoggle = positionOnDemandMenu;
    window.addEventListener("resize", positionOnDemandMenu);
  }

  // Human @mentions are resolved by the server before this fallback is used.
  function chooseOpener(detail, policy, resume) {
    const isOnDemand = a => {
      if (a.id === "claude" && policy === "unlimited") return false;
      if (a.id === "claude" && policy === "on_demand") return true;
      return Boolean(a.on_demand);
    };
    const allowed = detail.agents.filter(a => !a.standby && !isOnDemand(a) &&
      !(a.id === "claude" && policy === "disabled")).map(a => a.id);
    const selectable = id => detail.agents.some(a =>
      a.id === id && !a.standby && (a.id !== "claude" || policy !== "disabled"));
    const recent = detail.messages.filter(m => m.sender !== "system");
    const last = recent.at(-1);
    const step = last?.meta?.step;
    if (resume && step?.action === "advance" && selectable(step.to)) return step.to;
    if (resume && last?.sender === "human" && Array.isArray(last.mentions)) {
      const hit = last.mentions.find(selectable);
      if (hit) return hit;
    }

    // A task last touched before its owner already replied may be stale.
    const spoken = new Map();
    for (const m of recent) spoken.set(m.sender, m.created_at);
    if (resume) {
      const since = recent.findLast(m => m.sender === "human")?.created_at || 0;
      const task = detail.tasks.filter(t => allowed.includes(t.owner) &&
        ["todo", "claimed", "in_progress"].includes(t.status) &&
        t.updated_at >= since && t.updated_at > (spoken.get(t.owner) || 0))
        .sort((a, b) => b.updated_at - a.updated_at)[0];
      if (task) return task.owner;
    }
    return allowed.sort((a, b) => (spoken.get(a) || 0) - (spoken.get(b) || 0))[0];
  }

  const imageDrafts = new Map();
  const picker = $("#image-picker");
  const composer = $("#composer-bar");
  let sending = false;

  function draftImages() {
    return imageDrafts.get(state.currentRoomId) || [];
  }

  function renderDraftImages() {
    const tray = $("#image-tray");
    tray.replaceChildren();
    const items = draftImages();
    tray.hidden = !items.length;
    for (const item of items) {
      const button = document.createElement("button");
      button.title = "移除附件 · " + item.file.name;
      button.setAttribute("aria-label", button.title);
      if(item.image){
        const img=new Image();
        img.src=item.url;
        button.append(img);
      }else{
        button.className="doc-draft";
        button.textContent=item.file.name+" · "+(/\.(pdf|mp4|webm|mp3|wav)$/i.test(item.file.name)?"本地路径":"文本摘录");
      }
      button.onclick = () => {
        if (sending) return;
        items.splice(items.indexOf(item), 1);
        URL.revokeObjectURL(item.url);
        renderDraftImages();
      };
      tray.append(button);
    }
  }

  function addImages(files) {
    if (sending || !state.currentRoomId || state.roomDetail?.room.id !== state.currentRoomId) return;
    const items = draftImages();
    if (!state.roomDetail.chat_v2 && files.some(f=>!f.type.startsWith("image/"))) return alert("后端更新待生效，暂只支持图片");
    if (items.length + files.length > 6) return alert("每条消息最多 6 个附件");
    const raster=f=>/^image\/(png|jpeg|webp|gif)$/.test(f.type);
    if (files.some(f=>f.size>8*1024**2 || (!raster(f) && !/\.(txt|md|log|pdf|js|ts|jsx|tsx|cpp|c|h|hpp|cu|rs|go|sh|java|css|py|yaml|yml|csv|tsv|json|diff|patch|toml|mp4|webm|mp3|wav)$/i.test(f.name)))) {
      return alert("不支持该附件格式，或附件超过 8 MiB");
    }
    for (const file of files) items.push({file,image:raster(file),url:URL.createObjectURL(file)});
    imageDrafts.set(state.currentRoomId, items);
    renderDraftImages();
    $("#composer-input").focus();
  }

  function readImage({ file }) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error("图片读取失败，请重新选择"));
      reader.readAsDataURL(file);
    });
  }

  $("#add-image").onclick = () => picker.click();
  picker.onchange = () => {
    addImages([...picker.files]);
    picker.value = "";
  };
  $("#composer-input").addEventListener("paste", event => {
    const files = [...event.clipboardData.files].filter(f => f.type.startsWith("image/"));
    if (files.length) {
      event.preventDefault();
      addImages(files);
    }
  });
  composer.ondragover = event => {
    if (event.dataTransfer.types.includes("Files")) {
      event.preventDefault();
      composer.classList.add("dragging");
    }
  };
  composer.ondragleave = event => {
    if (!composer.contains(event.relatedTarget)) composer.classList.remove("dragging");
  };
  composer.ondrop = event => {
    event.preventDefault();
    composer.classList.remove("dragging");
    addImages([...event.dataTransfer.files]);
  };

  function imageGallery(names) {
    if (!names?.length) return "";
    return '<div class="image-gallery">' + names.map((name, i) => {
      const src = `/api/rooms/${encodeURIComponent(state.roomDetail.room.id)}/images/${encodeURIComponent(name)}`;
      return `<a target="_blank" rel="noopener" href="${src}"><img src="${src}" alt="图片 ${i + 1}" loading="lazy"></a>`;
    }).join("") + "</div>";
  }

  $("#chat-stream").addEventListener("click", async event => {
    const button = event.target.closest(".reuse-image");
    if (!button) return;
    const id = state.currentRoomId;
    try {
      const res = await fetch(button.previousElementSibling.querySelector("img").src);
      if (!res.ok) throw new Error("图片已不可用");
      const blob = await res.blob();
      if (id === state.currentRoomId) addImages([new File([blob], "历史图片", { type: blob.type })]);
    } catch (err) { alert(err.message); }
  });


  async function triggerContinue() {
    const roomId = state.currentRoomId;
    if (!roomId || state.roomDetail?.room.id !== roomId) return;
    const watch = state.roomDetail?.watch;
    if (watch?.phase === "claimed") return;
    const input = $("#composer-input");
    if (sending || state.roomDetail.is_running) return;
    const items = draftImages();
    const original = input.value;
    const reply=replies.get(roomId);
    const text = original.trim() || (items.length ? "请分析附件。" : "");
    if ((state.runMode === "direct" || watch || reply) && !text) {
      input.focus();
      return;
    }
    const body = {
      message: text,
      quote_id: reply?.id, excerpt: reply?.excerpt,
      run_mode: state.runMode,
      claude_policy: "custom",
      allow_edits: $("#ctrl-allow-edits").checked,
    };
    if (state.runMode === "auto") {
      body.first_speaker = chooseOpener(state.roomDetail, body.claude_policy, !text);
    }
    try {
      sending = true;
      $("#btn-continue").disabled = true;
      body.images = await Promise.all(items.filter(x=>x.image).map(readImage));
      body.files = await Promise.all(items.filter(x=>!x.image).map(async x=>({name:x.file.name,data:await readImage(x)})));
      if (state.currentRoomId !== roomId) return;
      await fetchJson(`/api/rooms/${encodeURIComponent(roomId)}/continue`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      items.forEach(item => URL.revokeObjectURL(item.url));
      imageDrafts.delete(roomId);
      if(replies.get(roomId)===reply) replies.delete(roomId);
      if(textDrafts.get(roomId)===original) textDrafts.delete(roomId);
      renderReply();
      if (roomId !== state.currentRoomId) return;
      renderDraftImages();
      if (input.value === original) input.value = "";
      if (state.roomDetail) {
        state.roomDetail.is_running = true;
        updateRunnerButtons();
      }
    } catch (err) {
      alert(`启动失败：${err.message}`);
    } finally {
      sending = false;
      updateRunnerButtons();
    }
  }

  async function triggerStop() {
    if (!state.currentRoomId) return;
    try {
      await fetchJson(`/api/rooms/${encodeURIComponent(state.currentRoomId)}/stop`, { method: "POST" });
    } catch (err) {
      console.error("Stop failed", err);
    }
  }

  function setWsPill(mode, text) {
    const pill = $("#ws-status");
    pill.className = `pill pill-ws ${mode}`;
    pill.querySelector(".ws-text").textContent = text;
  }

  function connectWs() {
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${window.location.host}/ws`);
    state.ws = ws;

    ws.onopen = async () => {
      setWsPill("connected", "实时已连接");
      syncAnnouncement();
      try {
        state.rooms = (await fetchJson("/api/rooms")).rooms;
        renderRooms();
        if (state.currentRoomId) await selectRoom(state.currentRoomId);
      } catch (error) {
        console.warn("Could not refresh rooms", error);
      }
    };
    ws.onclose = () => {
      setWsPill("disconnected", "重连中...");
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = setTimeout(connectWs, 2000);
    };
    ws.onerror = () => ws.close();

    ws.onmessage = async (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (msg.type === "hello") return;
      if (msg.type === "announcement_updated") {
        applyAnnouncement(msg.room_id, msg.data.announcement);
        return;
      }

      if (msg.type === "agents_updated" && msg.data?.agents) {
        if (msg.room_id === null) {
          state.defaults = msg.data.agents;
          if (!state.currentRoomId) applyMembers(state.defaults);
        } else if (msg.room_id === state.currentRoomId && msg.room_id === state.roomDetail?.room.id) {
          applyMembers(msg.data.agents);
        }
        return;
      }

      if (msg.type === "room_created") {
        const newRoom = msg.data?.room;
        if (newRoom) {
          state.rooms = (await fetchJson("/api/rooms")).rooms;
          renderRooms();
          if (state.currentRoomId === newRoom.id) await selectRoom(newRoom.id);
        }
        return;
      }

      if (state.roomDetail && state.currentRoomId!==state.roomDetail.room.id) return;
      if (!state.roomDetail && !["room_order_changed", "runner_state", "room_updated", "message"].includes(msg.type)) return;
      if (msg.type === "room_order_changed" || !state.roomDetail || msg.room_id !== state.currentRoomId) {
        try {
          const roomsRes = await fetchJson("/api/rooms");
          state.rooms = roomsRes.rooms || [];
          renderRooms();
        } catch {}
        return;
      }

      if (msg.type === "agent_state" && msg.data?.state) {
        const st = msg.data.state;
        state.roomDetail.agent_states[st.agent_id] = st;
        renderAgentCards();
      } else if (msg.type === "turn_stream" && msg.data) {
        if (msg.data.done) {
          state.liveStream = null;
        } else {
          state.liveStream = {
            agent_id: msg.data.agent_id,
            text: msg.data.text || "",
            step_note: msg.data.step_note || "",
          };
        }
        renderLiveStreamBubble();
      } else if (msg.type === "activity" && msg.data?.activity) {
        const act = msg.data.activity;
        state.roomDetail.activities = state.roomDetail.activities || [];
        const existing = state.roomDetail.activities.find(a=>a.id===act.id);
        if (existing) Object.assign(existing,act);
        else {
          state.roomDetail.activities.push(act);
          if (state.roomDetail.activities.length > 250) {
            state.roomDetail.activities.shift();
          }
        }
        renderActivities();
      } else if (msg.type === "message" && msg.data?.message) {
        const incoming = msg.data.message;
        if (!state.roomDetail.messages.some((m) => m.id === incoming.id)) {
          state.roomDetail.messages.push(incoming);
        }
        if (msg.data.turn_count != null) {
          state.roomDetail.room.turn_count = msg.data.turn_count;
        }
        renderRoomDetail();
      } else if (msg.type === "board_updated") {
        if (msg.data?.tasks) state.roomDetail.tasks = msg.data.tasks;
        if (msg.data?.leases) state.roomDetail.leases = msg.data.leases;
        renderRoomDetail();
      } else if (msg.type === "worktrees_updated") {
        if (msg.data?.worktrees) state.roomDetail.worktrees = msg.data.worktrees;
        renderRoomDetail();
      } else if (msg.type === "runner_state") {
        state.roomDetail.is_running = Boolean(msg.data?.is_running);
        if (!state.roomDetail.is_running) state.liveStream = null;
        state.rooms = state.rooms.map((r) =>
          r.id === state.currentRoomId ? { ...r, is_running: state.roomDetail.is_running } : r
        );
        renderRooms();
        renderRoomDetail();
      } else if (msg.type === "memory_updated") {
        if (modalAgentId && (!msg.data?.agent_id || msg.data.agent_id === modalAgentId)) {
          loadAgentMemory(modalAgentId);
        }
      } else if (msg.type === "room_updated" && msg.data?.room) {
        state.roomDetail.room = msg.data.room;
        if ("watch" in msg.data) state.roomDetail.watch = msg.data.watch;
        state.rooms = state.rooms.map((r) => (r.id === msg.data.room.id ? { ...r, ...msg.data.room, is_running: state.roomDetail.is_running } : r));
        renderRooms();
        renderRoomDetail();
      }
    };
  }

  const settings = $("#settings");
  let editor;
  const roleFields = ["notes", "prompt", "tags"];
  function showSettingsTab(tab) {
    const map = { roles: "#role-panel", display: "#display-panel", theme: "#theme-panel", docs: "#docs-panel", guide: "#guide-panel" };
    for (const [key, sel] of Object.entries(map)) {
      const active = key === tab;
      $(sel).hidden = !active;
      $(`#tab-${key}`).setAttribute("aria-pressed", String(active));
    }
    if (tab === "docs") {
      sdocState.scope = state.currentRoomId ? "room" : "global";
      sdocState.importing = false;
      loadSharedDocs();
    } else if (tab === "guide") {
      showGuideTab("unlock");
    }
  }
  $("#tab-roles").onclick = () => showSettingsTab("roles");
  $("#tab-display").onclick = () => showSettingsTab("display");
  $("#tab-theme").onclick = () => showSettingsTab("theme");
  $("#tab-docs").onclick = () => showSettingsTab("docs");
  $("#tab-guide").onclick = () => showSettingsTab("guide");

  function refreshAllAgentVisuals() {
    renderAgentCards();
    if (state.roomDetail) {
      renderRoomDetail();
      document.querySelectorAll("#chat-stream img.msg-avatar[data-agent-id]").forEach((img) => {
        const agent = state.agents[img.dataset.agentId];
        if (!agent) return;
        img.src = agentAvatarSrc(agent);
        img.className = `msg-avatar ${avatarLogoClass(agent)}`.trim();
      });
    }
    if (editor) {
      $("#role-list").querySelectorAll("button[data-id]").forEach((btn) => {
        const a = editor.agents[btn.dataset.id];
        const img = btn.querySelector("img");
        if (a && img) {
          img.src = agentAvatarSrc(a);
          img.className = avatarLogoClass(a);
        }
      });
      if (editor.id && editor.agents[editor.id]) selectRole(editor.id);
    }
    if (rosterDialog.open) renderRosterGrid();
    if (newRoomDialog.open) renderNewRoomParty();
    if (modalAgentId && !$("#character-modal").classList.contains("hidden")) {
      openCharacterModal(modalAgentId);
    }
  }

  const gijinkaOptions = settings.querySelectorAll("input[name=gijinka]");
  const curGijinka = document.documentElement.dataset.gijinka === "on" ? "on" : "off";
  gijinkaOptions.forEach((opt) => {
    opt.checked = opt.value === curGijinka;
    opt.onchange = () => {
      document.documentElement.dataset.gijinka = opt.value;
      try { localStorage.setItem("harnest.gijinka", opt.value); } catch {}
      refreshAllAgentVisuals();
    };
  });

  function keywords(text) {
    return [...new Set(text.split(/[·,，、]/).map(t => t.trim()).filter(Boolean))];
  }

  function previewRole() {
    $("#role-preview-tags").textContent = keywords($("#role-tags").value).join(" · ") || "尚未填写关键词";
  }

  function selectRole(id) {
    const a = editor.agents[id];
    editor.id = id;
    const d = editor.drafts[id];
    $("#role-list").querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", b.dataset.id === id));
    for (const key of roleFields) $("#role-" + key).value = d[key];
    $("#role-name").textContent = a.name;
    const rf = $("#role-face");
    rf.src = agentAvatarSrc(a);
    rf.className = avatarLogoClass(a);
    $("#role-panel").style.setProperty("--agent-accent", agentColor(a));
    $("#role-note").textContent = d.note;
    previewRole();
  }

  function openSettings(agentId) {
    const room = state.roomDetail?.room;
    const ready = room && room.id === state.currentRoomId && state.agentList.every(a => a.role_prompt);
    showSettingsTab(ready ? "roles" : "theme");
    $("#role-scope").textContent = ready ? "仅本房间 · " + room.title : "请先进入一个房间，再编辑成员角色。";
    $("#role-fields").hidden = !ready;
    editor = null;
    if (ready) {
      editor = { room: room.id, agents: { ...state.agents }, drafts: {} };
      $("#role-fields").disabled = false;
      $("#role-list").replaceChildren();
      for (const a of state.agentList) {
        editor.drafts[a.id] = { notes: a.role_notes, prompt: a.role_prompt, tags: a.role, note: "", revision: a.role_revision };
        const button = document.createElement("button");
        button.dataset.id = a.id;
        button.textContent = a.name;
        const avatar = document.createElement("img");
        avatar.src = agentAvatarSrc(a);
        avatar.className = avatarLogoClass(a);
        avatar.alt = "";
        button.prepend(avatar);
        button.onclick = () => selectRole(a.id);
        $("#role-list").append(button);
      }
      const standby = !state.agents.gpt || state.agents.gpt.standby;
      $("#role-cost").textContent = standby ? "GPT 未加入或待命中，可手动编辑" : "GPT-6.1 Terra · low · 仅生成草稿";
      $("#role-draft").disabled = standby;
      selectRole(agentId || state.agentList[0].id);
    }
    settings.showModal();
    settings.scrollTop = 0;
  }
  $("#btn-settings").onclick = () => openSettings();
  settings.onclose = () => { editor = null; };
  for (const key of roleFields) {
    $("#role-" + key).oninput = event => {
      const d = editor.drafts[editor.id];
      d[key] = event.target.value;
      d.note = key === "notes" ? "点击「AI 优化」生成提示词和关键词，或直接编辑下方内容。" : "尚未保存";
      $("#role-note").textContent = d.note;
      previewRole();
    };
  }
  $("#role-reset").onclick = () => {
    const a = editor.agents[editor.id];
    Object.assign(editor.drafts[a.id], { notes: "", prompt: a.default_prompt, tags: a.default_role, note: "已载入默认值，保存后生效" });
    selectRole(a.id);
  };
  async function submitRole(generate) {
    const session = editor;
    const { room, id } = session;
    const d = session.drafts[id];
    if (generate && !d.notes.trim()) {
      $("#role-note").textContent = "先写几个描述角色的词，口语也可以。";
      $("#role-notes").focus();
      return;
    }
    $("#role-fields").disabled = true;
    $("#role-note").textContent = generate ? "正在整理角色描述和关键词…" : "保存中…";
    try {
      const result = await fetchJson(`/api/rooms/${encodeURIComponent(room)}/roles/${id}${generate ? "/draft" : ""}`, {
        method: generate ? "POST" : "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(generate ? { notes: d.notes } :
          { notes: d.notes, prompt: d.prompt, keywords: keywords(d.tags), revision: d.revision }),
      });
      if (generate) {
        Object.assign(d, { prompt: result.prompt, tags: result.role, note: "草稿未保存。" + (result.note || "请核对后保存。") });
      } else {
        const saved = result.agents.find(a => a.id === id);
        Object.assign(d, { revision: saved.role_revision, tags: saved.role, prompt: saved.role_prompt, note: "已保存，下轮生效" });
        if (state.currentRoomId === room) applyMembers(result.agents);
      }
    } catch (err) {
      d.note = err.message;
    } finally {
      if (session === editor) {
        $("#role-fields").disabled = false;
        selectRole(id);
      }
    }
  }
  $("#role-draft").onclick = () => submitRole(true);
  $("#role-save").onclick = () => submitRole(false);
  const themeOptions = settings.querySelectorAll("input[name=theme]");
  const root = document.documentElement;
  themeOptions[0].checked = true;
  themeOptions.forEach((option) => {
    if (option.value === root.dataset.theme) option.checked = true;
    option.onchange = () => {
      root.dataset.theme = option.value;
      try { localStorage.setItem("harnest.theme", option.value); }
      catch { settings.querySelector("#theme-panel p").textContent = "无法保存偏好，本次切换仅在当前页面生效。"; }
    };
  });

  // Hover previews the roster. A click keeps it open while editing selectors.
  const members = $(".members");
  const toggle = $("#members-toggle");
  const roster = $("#members-panel");
  let pinned = false;
  let hoverTimer;
  function showMembers(open, pin = false) {
    clearTimeout(hoverTimer);
    pinned = pin;
    roster.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  }
  toggle.onclick = () => showMembers(!pinned, !pinned);
  members.onpointerenter = (event) => {
    if (event.pointerType === "mouse" && roster.hidden) {
      hoverTimer = setTimeout(() => showMembers(true), 220);
    }
  };
  members.onpointerleave = () => {
    if (!pinned) showMembers(false);
  };
  roster.onfocusin = () => { pinned = true; };
  document.addEventListener("pointerdown", (event) => {
    if (!members.contains(event.target)) showMembers(false);
  });
  document.addEventListener("focusin", (event) => {
    if (!members.contains(event.target)) showMembers(false);
  });

  const drawers = document.querySelectorAll(".drawer-toggle");
  const compact = matchMedia("(max-width: 980px)");
  const splitters = document.querySelectorAll(".splitter");
  const layout = {};
  try { Object.assign(layout, JSON.parse(localStorage.getItem("harnest.layout"))); } catch {}
  function saveLayout() {
    try { localStorage.setItem("harnest.layout", JSON.stringify(layout)); } catch {}
  }

  function resizePanels(priority = "left") {
    if (compact.matches) return;
    const w = workspace.clientWidth;
    const visible = { left: !layout.collapsed, right: workspace.dataset.drawer === "right" };
    const min = { left: 226, right: 306 };
    const max = { left: 480, right: 640 };
    const widths = {
      left: layout.left || Math.min(300, w * .19),
      right: layout.right || Math.min(420, w * .26),
    };
    // Allocate the stationary panel first, reserving space for the conversation.
    let budget = w - 440;
    for (const side of priority === "left" ? ["right", "left"] : ["left", "right"]) {
      const reserve = side !== priority && visible[priority] ? min[priority] : 0;
      widths[side] = Math.round(Math.max(min[side], Math.min(widths[side], max[side], budget - reserve)));
      if (visible[side]) budget -= widths[side];
    }
    for (const bar of splitters) {
      const side = bar.dataset.side;
      const other = side === "left" ? "right" : "left";
      workspace.style.setProperty("--" + side + "-width", widths[side] + "px");
      bar.setAttribute("aria-valuemin", min[side]);
      bar.setAttribute("aria-valuemax", Math.min(max[side], w - 440 - (visible[other] ? widths[other] : 0)));
      bar.setAttribute("aria-valuenow", widths[side]);
    }
  }

  for (const bar of splitters) {
    const side = bar.dataset.side;
    const direction = side === "left" ? 1 : -1;
    function adjust(value) {
      layout[side] = Math.max(+bar.ariaValueMin, Math.min(+bar.ariaValueMax, value));
      resizePanels(side);
    }
    bar.onpointerdown = event => {
      if (event.button !== 0 || !event.isPrimary) return;
      event.preventDefault();
      const start = event.clientX;
      const width = bar.parentElement.offsetWidth;
      bar.setPointerCapture(event.pointerId);
      bar.classList.add("dragging");
      bar.onpointermove = e => {
        if (e.pointerId === event.pointerId) adjust(width + direction * (e.clientX - start));
      };
    };
    bar.onlostpointercapture = () => {
      bar.onpointermove = null;
      bar.classList.remove("dragging");
      saveLayout();
    };
    bar.ondblclick = () => {
      delete layout[side];
      resizePanels(side);
      saveLayout();
    };
    bar.onkeydown = event => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      adjust(bar.parentElement.offsetWidth + direction * (event.key === "ArrowRight" ? 16 : -16));
      saveLayout();
    };
  }
  window.addEventListener("resize", () => resizePanels());

  function setDrawer(side = "") {
    showMembers(false);
    const stream = $("#chat-stream");
    const follow = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 90;
    workspace.dataset.drawer = side;
    workspace.classList.toggle("left-hidden", !compact.matches && !!layout.collapsed);
    resizePanels();
    if (follow) stream.scrollTop = stream.scrollHeight;
    drawers.forEach(button => {
      const left = button.dataset.panel === "left";
      const open = left && !compact.matches ? !layout.collapsed : side === button.dataset.panel;
      button.setAttribute("aria-expanded", String(open));
      button.title = (open ? "收起" : "展开") + (left ? "房间栏" : "执行面板");
    });
  }
  drawers.forEach(button => {
    button.onclick = () => {
      if (!compact.matches && button.dataset.panel === "left") {
        layout.collapsed = !layout.collapsed;
        saveLayout();
        setDrawer(workspace.dataset.drawer);
      } else setDrawer(button.getAttribute("aria-expanded") === "true" ? "" : button.dataset.panel);
    };
  });
  $("#scrim").onclick = () => setDrawer();
  $("#room-list").onclick = (event) => {
    if (event.target.closest(".room-item") && matchMedia("(max-width: 980px)").matches) setDrawer();
  };
  compact.onchange = () => setDrawer();
  setDrawer();

  // Right tabs
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`#tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  // Activity filter pills
  document.querySelectorAll("#activity-filters .filter-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#activity-filters .filter-pill").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.activityFilter = btn.dataset.filter;
      renderActivities();
    });
  });

  function setRunMode(mode) {
    state.runMode = mode;
    document.querySelectorAll("#mode-switch .mode-btn").forEach(button => {
      button.classList.toggle("active", button.dataset.runMode === mode);
    });
    $("#composer-input").placeholder = mode === "direct" ? "输入问题，或 @ 指定成员…"
      : $("#ctrl-allow-edits").checked ? "输入目标… 长实验默认等待，结束后自动分析" : "只读分析，不启动实验";
    updateRunnerButtons();
  }

  $("#ctrl-allow-edits").addEventListener("change", event => {
    localStorage.setItem("harnest:read-only", event.target.checked ? "no" : "yes");
    setRunMode(state.runMode);
  });
  document.querySelectorAll("#mode-switch .mode-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      setRunMode(btn.dataset.runMode);
      if (state.currentRoomId) localStorage.setItem("harnest:mode:" + state.currentRoomId, state.runMode);
    });
  });

  // Quick @mention buttons
  document.querySelectorAll(".qm-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const input = $("#composer-input");
      const token = btn.dataset.mention;
      if (!input.value.includes(token.trim())) {
        input.value = `${token}${input.value}`;
      }
      input.focus();
    });
  });

  // === New Room Dialog ===
  const newRoomDialog = $("#new-room-dialog");
  const newRoomForm = $("#new-room-form");

  function renderNewRoomParty() {
    const grid = $("#nr-party-grid");
    const unlocked = state.defaults || [];
    if (!unlocked.length) {
      grid.innerHTML = '<div class="empty-state-sm">本机暂未检测到已解锁的 AI CLI，请先点击右上角「打开角色库」安装并解锁角色。</div>';
      $("#new-room-submit").disabled = true;
      return;
    }
    $("#new-room-submit").disabled = false;
    grid.innerHTML = unlocked.map((a) => `
      <label class="party-card" style="--agent-accent:${agentColor(a)}">
        <input type="checkbox" name="nr-agent" value="${escapeHtml(a.id)}" checked />
        <img class="${avatarLogoClass(a)}" src="${agentAvatarSrc(a)}" alt="${escapeHtml(a.name)}" />
        <div class="party-card-info">
          <strong>${escapeHtml(a.name)}</strong>
          <small>${escapeHtml(a.harness)}</small>
        </div>
      </label>
    `).join("");
  }

  function openNewRoomDialog() {
    $("#nr-error").textContent = "";
    $("#nr-title").value = "";
    const recentRepos = [...new Set([
      state.roomDetail?.room?.repo_path,
      ...state.rooms.map((r) => r.repo_path),
      state.defaultRepoPath,
    ].filter(Boolean))];
    $("#nr-repo").value = recentRepos[0] || "";
    $("#nr-repo-history").innerHTML = recentRepos
      .map((p) => `<option value="${escapeHtml(p)}"></option>`)
      .join("");
    renderNewRoomParty();
    newRoomDialog.showModal();
    $("#nr-title").focus();
  }

  $("#btn-new-room").addEventListener("click", openNewRoomDialog);
  $("#standby-new-room").addEventListener("click", openNewRoomDialog);
  $("#new-room-close").addEventListener("click", () => newRoomDialog.close());
  $("#new-room-cancel").addEventListener("click", () => newRoomDialog.close());
  $("#nr-open-roster").addEventListener("click", () => {
    newRoomDialog.close();
    openRosterDialog();
  });

  newRoomForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#nr-error");
    errEl.textContent = "";
    const selectedIds = [...newRoomForm.querySelectorAll('input[name="nr-agent"]:checked')].map((el) => el.value);
    if (!selectedIds.length) {
      errEl.textContent = "请至少选择 1 位已解锁的 AI 成员出战";
      return;
    }
    const mode = newRoomForm.querySelector('input[name="nr-mode"]:checked')?.value || "discuss";
    const submitBtn = $("#new-room-submit");
    submitBtn.disabled = true;
    try {
      const res = await fetchJson("/api/rooms", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: $("#nr-title").value.trim(),
          repo_path: $("#nr-repo").value.trim() || null,
          mode,
          agent_ids: selectedIds,
        }),
      });
      newRoomDialog.close();
      state.rooms = (await fetchJson("/api/rooms")).rooms || [];
      renderRooms();
      await selectRoom(res.room.id);
      setDrawer();
      $("#composer-input").focus();
    } catch (err) {
      errEl.textContent = err.message;
    } finally {
      submitBtn.disabled = false;
    }
  });

  // === Game-Style Character Roster (Master-Detail Hero Gallery) ===
  const rosterDialog = $("#roster-dialog");
  const customForm = $("#custom-agent-form");
  const rosterDetail = $("#roster-detail");
  let rosterCatalog = [];
  let rosterFilter = "all";        // 'all' | 'unlocked' | 'locked'
  let rosterSelectedId = null;

  function copyCmd(text, btn) {
    navigator.clipboard?.writeText(text).then(() => {
      const orig = btn.textContent;
      btn.textContent = "已复制";
      setTimeout(() => { btn.textContent = orig; }, 1200);
    }).catch(() => {});
  }

  function setCustomFormOpen(open) {
    customForm.hidden = !open;
    rosterDetail.hidden = open;
    $("#roster-add-toggle").textContent = open ? "返回图鉴" : "+ 自定义角色";
    if (open) $("#ca-id").focus();
  }

  function renderHeroCard(entry) {
    const stateCls = entry.unlocked ? "unlocked" : (entry.installed ? "benched" : "locked");
    const protoLabel = entry.driver_type === "acp" ? "ACP" : "原生";
    const selectedCls = entry.id === rosterSelectedId ? "selected" : "";
    const badgeInner = stateCls === "locked"
      ? '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>'
      : "";
    const showGijinka = useGijinka(entry);

    if (showGijinka) {
      const miniLogo = entry.logo_url
        ? `<img class="hero-mini-logo" src="${entry.logo_url}" alt="" />`
        : "";
      return `
        <button type="button" class="hero-card style-gijinka ${stateCls} ${selectedCls}" data-select-hero="${escapeHtml(entry.id)}"
                style="--agent-accent:${entry.accent || "#64748b"}">
          <img class="hero-card-art" src="${entry.card_url || entry.character_url || entry.avatar_url}" alt="${escapeHtml(entry.name)}" loading="lazy" />
          <div class="hero-card-top">
            <span class="hero-card-top-left">${miniLogo}<span class="hero-proto">${protoLabel}</span></span>
            <span class="hero-badge ${stateCls}" title="${stateCls === "unlocked" ? "已解锁" : stateCls === "benched" ? "已停用" : "未解锁"}">${badgeInner}</span>
          </div>
          <div class="hero-card-scrim">
            <strong class="hero-card-name">${escapeHtml(entry.name)}</strong>
            <span class="hero-card-sub">${escapeHtml(entry.harness)}</span>
          </div>
          <span class="hero-card-bar"></span>
        </button>
      `;
    }

    const brandPlate = entry.logo_url
      ? `<div class="hero-brand-plate"><img src="${entry.logo_url}" alt="${escapeHtml(entry.name)}" loading="lazy" /></div>`
      : `<div class="hero-brand-plate is-monogram">${escapeHtml(agentMonogram(entry))}</div>`;

    return `
      <button type="button" class="hero-card style-brand ${stateCls} ${selectedCls}" data-select-hero="${escapeHtml(entry.id)}"
              style="--agent-accent:${entry.accent || "#64748b"}">
        <div class="hero-card-top">
          <span class="hero-proto">${protoLabel}</span>
          <span class="hero-badge ${stateCls}" title="${stateCls === "unlocked" ? "已解锁" : stateCls === "benched" ? "已停用" : "未解锁"}">${badgeInner}</span>
        </div>
        <div class="hero-brand-stage">${brandPlate}</div>
        <div class="hero-brand-foot">
          <strong class="hero-card-name">${escapeHtml(entry.name)}</strong>
          <span class="hero-card-sub">${escapeHtml(entry.harness)}</span>
        </div>
        <span class="hero-card-bar"></span>
      </button>
    `;
  }

  function renderRosterInspector() {
    const entry = rosterCatalog.find((e) => e.id === rosterSelectedId) || rosterCatalog[0];
    if (!entry) {
      rosterDetail.innerHTML = '<div class="empty-state-sm" style="padding:32px;">暂无角色数据</div>';
      return;
    }
    rosterSelectedId = entry.id;
    const stateCls = entry.unlocked ? "unlocked" : (entry.installed ? "benched" : "locked");
    const statusText = entry.unlocked ? "已解锁 · 就绪" : (entry.installed ? "已安装 · 已停用" : "未解锁");
    const protoLabel = entry.driver_type === "acp" ? "ACP 通用协议" : "原生 CLI 驱动";
    const versionDisplay = entry.version || (entry.installed ? "已检测到命令" : "未安装");
    const inRoom = Boolean(state.currentRoomId && state.roomDetail?.room.id === state.currentRoomId);
    const alreadyInRoom = inRoom && Boolean(state.agents[entry.id]);

    let actionBlock = "";
    if (entry.installed) {
      const inviteBtn = (entry.unlocked && inRoom && !alreadyInRoom)
        ? `<button type="button" class="btn-primary" id="ins-invite">+ 邀请加入当前房间</button>`
        : (entry.unlocked && alreadyInRoom
          ? `<button type="button" class="btn-secondary roster-mini-btn danger" id="ins-leave" ${(state.agentList.length <= 1 || state.roomDetail?.is_running) ? "disabled" : ""}>移出当前房间</button>`
          : "");
      const deleteBtn = !entry.builtin
        ? `<button type="button" class="btn-secondary roster-mini-btn danger" id="ins-delete">删除自定义角色</button>`
        : "";
      actionBlock = `
        <label class="inspector-switch-row">
          <div>
            <strong>${entry.enabled ? "已在角色库中启用" : "已停用（不在主界面显示）"}</strong>
            <small>关闭后，该角色将从新建房间和默认小队中隐藏</small>
          </div>
          <input type="checkbox" id="ins-enable" ${entry.enabled ? "checked" : ""} />
        </label>
        ${(inviteBtn || deleteBtn) ? `<div class="inspector-actions">${inviteBtn}${deleteBtn}</div>` : ""}
      `;
    } else {
      const cmdRows = [];
      if (entry.install_cmd) {
        cmdRows.push(`
          <div class="roster-cmd-row">
            <code title="${escapeHtml(entry.install_cmd)}">${escapeHtml(entry.install_cmd)}</code>
            <button type="button" class="roster-copy-btn" data-copy="${escapeHtml(entry.install_cmd)}">复制安装</button>
          </div>
        `);
      }
      if (entry.auth_cmd) {
        cmdRows.push(`
          <div class="roster-cmd-row">
            <code title="${escapeHtml(entry.auth_cmd)}">${escapeHtml(entry.auth_cmd)}</code>
            <button type="button" class="roster-copy-btn" data-copy="${escapeHtml(entry.auth_cmd)}">复制登录</button>
          </div>
        `);
      }
      const deleteBtn = !entry.builtin
        ? `<button type="button" class="btn-secondary roster-mini-btn danger" id="ins-delete">删除</button>`
        : "";
      actionBlock = `
        <div class="unlock-box">
          <div class="unlock-box-title">解锁方式 · 安装并在终端完成登录</div>
          ${cmdRows.join("") || `<p class="dialog-sub">请确保命令 <code>${escapeHtml(entry.binary || entry.id)}</code> 在 PATH 中可执行。</p>`}
          <div class="inspector-actions">
            <button type="button" class="btn-primary" id="ins-probe">检测并解锁</button>
            ${deleteBtn}
          </div>
        </div>
      `;
    }

    const showGijinka = useGijinka(entry);
    let headerBlock = "";
    if (showGijinka) {
      const miniLogo = entry.logo_url
        ? `<img class="hero-mini-logo" src="${entry.logo_url}" alt="" />`
        : "";
      headerBlock = `
        <div class="inspector-hero ${stateCls}" style="--agent-accent:${entry.accent || "#64748b"}">
          <img class="inspector-art" src="${entry.card_url || entry.character_url || entry.avatar_url}" alt="${escapeHtml(entry.name)}" />
          <div class="inspector-hero-scrim">
            <div class="inspector-title-row">
              ${miniLogo}
              <h3>${escapeHtml(entry.name)}</h3>
              <span class="inspector-status-pill ${stateCls}">${statusText}</span>
            </div>
            <div class="inspector-role">${escapeHtml(entry.role)}</div>
          </div>
        </div>
      `;
    } else {
      const plate = entry.logo_url
        ? `<div class="inspector-brand-plate"><img src="${entry.logo_url}" alt="${escapeHtml(entry.name)}" /></div>`
        : `<div class="inspector-brand-plate is-monogram">${escapeHtml(agentMonogram(entry))}</div>`;
      headerBlock = `
        <div class="inspector-brand-head ${stateCls}" style="--agent-accent:${entry.accent || "#64748b"}">
          ${plate}
          <div class="inspector-brand-meta">
            <div class="inspector-title-row">
              <h3>${escapeHtml(entry.name)}</h3>
              <span class="inspector-status-pill ${stateCls}">${statusText}</span>
            </div>
            <div class="inspector-role">${escapeHtml(entry.role)}</div>
          </div>
        </div>
      `;
    }

    const docsLink = entry.docs_url
      ? `<a class="docs-ext-link" href="${escapeHtml(entry.docs_url)}" target="_blank" rel="noopener noreferrer">官方文档 ↗</a>`
      : "";
    const configTip = `配置方式：先在终端运行 \`${entry.auth_cmd || entry.binary || entry.id}\` 完成登录与模型配置（也兼容 CC Switch 等工具写入的本地配置/环境变量），Harnest 在选择默认模型时会自动沿用。`;
    const guideBlock = (entry.usage_guide || entry.docs_url)
      ? `<div class="usage-guide-card"><div class="usage-guide-head"><strong>使用说明与定位</strong>${docsLink}</div>${entry.usage_guide ? `<p>${escapeHtml(entry.usage_guide)}</p>` : ""}<div class="usage-config-tip">${escapeHtml(configTip)}</div></div>`
      : `<p class="inspector-desc">${escapeHtml(entry.description || entry.role)}</p>`;

    rosterDetail.innerHTML = `
      ${headerBlock}
      <div class="inspector-body">
        ${guideBlock}
        <div class="inspector-specs">
          <div class="spec-item"><span>驱动协议</span><strong>${protoLabel}</strong></div>
          <div class="spec-item"><span>认证方式</span><strong>${escapeHtml(entry.auth_mode)}</strong></div>
          <div class="spec-item"><span>命令标识</span><strong title="${escapeHtml(entry.binary_path || entry.binary)}">${escapeHtml(entry.binary || entry.id)}</strong></div>
          <div class="spec-item"><span>环境状态</span><strong title="${escapeHtml(entry.binary_path || versionDisplay)}">${escapeHtml(versionDisplay)}</strong></div>
        </div>
        ${actionBlock}
        <details class="roster-path-details">
          <summary>高级配置 · 自定义 CLI 路径</summary>
          <div class="roster-path-row">
            <input type="text" id="ins-bin-input" value="${escapeHtml(entry.custom_binary || "")}" placeholder="${escapeHtml(entry.binary_path || entry.binary || "/path/to/cli")}" />
            <button type="button" class="roster-mini-btn" id="ins-save-bin">保存并检测</button>
          </div>
        </details>
      </div>
    `;

    rosterDetail.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", () => copyCmd(btn.dataset.copy, btn));
    });
    const enableCb = $("#ins-enable");
    if (enableCb) {
      enableCb.addEventListener("change", async () => {
        enableCb.disabled = true;
        try {
          const res = await fetchJson(`/api/agents/${encodeURIComponent(entry.id)}/preference`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: enableCb.checked }),
          });
          applyCatalogPayload(res);
        } catch (err) {
          alert(`更新失败：${err.message}`);
          enableCb.checked = !enableCb.checked;
        } finally {
          enableCb.disabled = false;
        }
      });
    }
    const saveBinBtn = $("#ins-save-bin");
    if (saveBinBtn) {
      saveBinBtn.addEventListener("click", async () => {
        const input = $("#ins-bin-input");
        saveBinBtn.disabled = true;
        try {
          const res = await fetchJson(`/api/agents/${encodeURIComponent(entry.id)}/preference`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ custom_binary: input ? input.value.trim() : "" }),
          });
          applyCatalogPayload(res);
        } catch (err) {
          alert(`路径保存失败：${err.message}`);
        } finally {
          saveBinBtn.disabled = false;
        }
      });
    }
    const probeBtn = $("#ins-probe");
    if (probeBtn) probeBtn.addEventListener("click", () => probeRoster(probeBtn));
    const inviteBtn = $("#ins-invite");
    if (inviteBtn) {
      inviteBtn.addEventListener("click", async () => {
        const rid = state.currentRoomId;
        if (!rid) return;
        inviteBtn.disabled = true;
        try {
          const res = await fetchJson(`/api/rooms/${encodeURIComponent(rid)}/agents/${encodeURIComponent(entry.id)}`, {
            method: "POST",
          });
          applyMembers(res.agents);
          renderRosterInspector();
        } catch (err) {
          alert(`邀请失败：${err.message}`);
          inviteBtn.disabled = false;
        }
      });
    }
    const leaveBtn = $("#ins-leave");
    if (leaveBtn) {
      leaveBtn.addEventListener("click", () => removeRoomAgent(entry.id));
    }
    const deleteBtn = $("#ins-delete");
    if (deleteBtn) {
      deleteBtn.addEventListener("click", async () => {
        if (!confirm(`确定删除自定义角色 @${entry.id} 吗？`)) return;
        try {
          const res = await fetchJson(`/api/agents/custom/${encodeURIComponent(entry.id)}`, { method: "DELETE" });
          rosterSelectedId = null;
          applyCatalogPayload(res);
        } catch (err) {
          alert(`删除失败：${err.message}`);
        }
      });
    }
  }

  function renderRosterGrid() {
    const unlocked = rosterCatalog.filter((e) => e.unlocked);
    const locked = rosterCatalog.filter((e) => !e.unlocked);
    $("#rf-all").textContent = String(rosterCatalog.length);
    $("#rf-unlocked").textContent = String(unlocked.length);
    $("#rf-locked").textContent = String(locked.length);

    const list = rosterFilter === "unlocked"
      ? unlocked
      : rosterFilter === "locked"
        ? locked
        : [...unlocked, ...locked];

    if (!list.some((e) => e.id === rosterSelectedId)) {
      rosterSelectedId = list[0]?.id || rosterCatalog[0]?.id || null;
    }

    const grid = $("#roster-grid");
    grid.innerHTML = list.length
      ? list.map(renderHeroCard).join("")
      : '<div class="empty-state-sm" style="grid-column:1/-1;padding:28px;">当前分类下暂无角色</div>';

    grid.querySelectorAll("[data-select-hero]").forEach((card) => {
      card.addEventListener("click", () => {
        rosterSelectedId = card.dataset.selectHero;
        setCustomFormOpen(false);
        renderRosterGrid();
        renderRosterInspector();
      });
    });

    if (customForm.hidden) renderRosterInspector();
  }

  function applyCatalogPayload(payload) {
    rosterCatalog = payload.catalog || [];
    state.defaults = payload.agents || [];
    updateRosterBadge(payload.unlocked_count, payload.total_count);
    if (!state.currentRoomId) applyMembers(state.defaults);

    $("#roster-summary").textContent =
      `已解锁 ${payload.unlocked_count} / ${payload.total_count} 位角色 · 自动探测本机 CLI，有什么就显示什么`;
    renderRosterGrid();
  }

  async function openRosterDialog(refresh = false) {
    setCustomFormOpen(false);
    if (rosterCatalog.length) renderRosterGrid();
    rosterDialog.showModal();
    $("#roster-summary").textContent = "正在检测本机 CLI 环境…";
    try {
      const payload = await fetchJson(`/api/agents/catalog?refresh=${refresh ? "true" : "false"}`);
      applyCatalogPayload(payload);
    } catch (err) {
      $("#roster-summary").textContent = `加载角色库失败：${err.message}`;
    }
  }

  async function probeRoster(triggerBtn) {
    const btn = triggerBtn || $("#roster-probe");
    const labelEl = btn.querySelector("span") || btn;
    const orig = labelEl.textContent;
    btn.disabled = true;
    labelEl.textContent = "检测中…";
    try {
      const payload = await fetchJson("/api/agents/probe", { method: "POST" });
      applyCatalogPayload(payload);
    } catch (err) {
      alert(`环境检测失败：${err.message}`);
    } finally {
      btn.disabled = false;
      labelEl.textContent = orig;
    }
  }

  $("#roster-filters").querySelectorAll(".roster-filter-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      $("#roster-filters").querySelectorAll(".roster-filter-tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      rosterFilter = tab.dataset.rfilter;
      renderRosterGrid();
    });
  });

  $("#btn-roster").addEventListener("click", () => openRosterDialog(false));
  $("#btn-roster-panel").addEventListener("click", () => {
    showMembers(false);
    openRosterDialog(false);
  });
  $("#standby-roster").addEventListener("click", () => openRosterDialog(false));
  $("#roster-close").addEventListener("click", () => rosterDialog.close());
  $("#roster-probe").addEventListener("click", () => probeRoster($("#roster-probe")));
  $("#roster-add-toggle").addEventListener("click", () => setCustomFormOpen(customForm.hidden));
  $("#ca-cancel").addEventListener("click", () => setCustomFormOpen(false));
  customForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#ca-error");
    errEl.textContent = "";
    const argsRaw = $("#ca-args").value.trim();
    const acpArgs = argsRaw ? argsRaw.split(/\s+/).filter(Boolean) : ["acp"];
    try {
      const res = await fetchJson("/api/agents/custom", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: $("#ca-id").value.trim().toLowerCase(),
          name: $("#ca-name").value.trim(),
          binary: $("#ca-binary").value.trim(),
          acp_args: acpArgs,
          role: $("#ca-role").value.trim() || "自定义协作角色",
          accent: $("#ca-accent").value || "#4dabf7",
        }),
      });
      customForm.reset();
      $("#ca-args").value = "acp";
      rosterSelectedId = res.agent_id;
      setCustomFormOpen(false);
      applyCatalogPayload(res);
    } catch (err) {
      errEl.textContent = err.message;
    }
  });

  // === Quick Guide (inside Settings) ===
  const guidePanel = $("#guide-panel");
  function showGuideTab(key) {
    $("#guide-tabs").querySelectorAll(".guide-tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.gtab === key);
    });
    guidePanel.querySelectorAll(".guide-pane").forEach((p) => {
      p.hidden = p.dataset.gpane !== key;
    });
  }
  $("#guide-tabs").querySelectorAll(".guide-tab").forEach((t) => {
    t.addEventListener("click", () => showGuideTab(t.dataset.gtab));
  });
  $("#guide-open-roster").addEventListener("click", () => {
    settings.close();
    openRosterDialog(false);
  });
  $("#guide-open-new-room").addEventListener("click", () => {
    settings.close();
    openNewRoomDialog();
  });

  $("#btn-continue").addEventListener("click", triggerContinue);
  $("#btn-stop").addEventListener("click", triggerStop);
  $("#composer-input").addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      triggerContinue();
    }
  });
  $("#btn-refresh").addEventListener("click", () => loadAll());
  $("#modal-close").addEventListener("click", closeModal);
  $("#modal-backdrop").addEventListener("click", closeModal);
  const sdocState = { scope: "room", docs: [], activeId: null, creating: false, importing: false };
  const SDOC_MODE_LABELS = { skill: "按需 Skill", always: "常驻", manual: "手动 @引用" };

  function renderSharedDocsList() {
    const listEl = $("#sdoc-list");
    if (!sdocState.docs.length) {
      listEl.innerHTML = `<div class="sdoc-empty" style="padding:20px 8px">${sdocState.scope === "room" ? "当前房间暂无共享文档" : "全局共享 Skill 库为空"}</div>`;
      return;
    }
    listEl.innerHTML = sdocState.docs
      .map((d) => {
        const active = d.id === sdocState.activeId ? " active" : "";
        const src = d.source_agent ? ` · ${escapeHtml(d.source_agent)}` : "";
        return (
          `<button type="button" class="sdoc-item${active}" data-doc-id="${escapeHtml(d.id)}">` +
          `<div class="sdoc-item-top"><span class="sdoc-item-name">${escapeHtml(d.name)}</span>` +
          `<span class="sdoc-badge">${escapeHtml(SDOC_MODE_LABELS[d.mode] || d.mode)}${src}</span></div>` +
          `<div class="sdoc-item-desc">${escapeHtml(d.description || "无描述")}</div></button>`
        );
      })
      .join("");
  }

  function showSharedDocForm(doc) {
    sdocState.importing = false;
    $("#sdoc-import-pane").hidden = true;
    $("#sdoc-empty").hidden = true;
    $("#sdoc-form").hidden = false;
    $("#sdoc-versions-box").hidden = true;
    $("#sdoc-status").textContent = "";
    if (doc) {
      sdocState.creating = false;
      sdocState.activeId = doc.id;
      $("#sdoc-name").value = doc.name || "";
      $("#sdoc-mode").value = doc.mode || "skill";
      $("#sdoc-desc").value = doc.description || "";
      $("#sdoc-content").value = doc.content || "";
      $("#sdoc-ref-tag").textContent = `@doc:${doc.slug}`;
      $("#sdoc-rev-info").textContent = `v${doc.revision || 1} · ${doc.updated_by || "human"}`;
      $("#sdoc-meta-bar").hidden = false;
      $("#sdoc-btn-delete").hidden = false;
    } else {
      sdocState.creating = true;
      sdocState.activeId = null;
      $("#sdoc-name").value = "";
      $("#sdoc-mode").value = "skill";
      $("#sdoc-desc").value = "";
      $("#sdoc-content").value = "";
      $("#sdoc-meta-bar").hidden = true;
      $("#sdoc-btn-delete").hidden = true;
    }
    renderSharedDocsList();
  }

  async function loadSharedDocs(keepActiveId = null) {
    const rid = state.currentRoomId || "";
    if (sdocState.scope === "room" && !rid) {
      sdocState.scope = "global";
    }
    $("#sdoc-tab-room").classList.toggle("active", sdocState.scope === "room");
    $("#sdoc-tab-global").classList.toggle("active", sdocState.scope === "global");
    $("#sdoc-tab-room").disabled = !rid;
    const qs = new URLSearchParams({ scope: sdocState.scope, room_id: rid });
    const data = await fetchJson(`/api/shared-docs?${qs.toString()}`);
    sdocState.docs = data.docs || [];
    const targetId = keepActiveId || sdocState.activeId;
    const found = sdocState.docs.find((d) => d.id === targetId) || sdocState.docs[0] || null;
    if (found && !sdocState.importing) {
      showSharedDocForm(found);
    } else if (!sdocState.importing) {
      sdocState.activeId = null;
      $("#sdoc-form").hidden = true;
      $("#sdoc-import-pane").hidden = true;
      $("#sdoc-empty").hidden = false;
      renderSharedDocsList();
    } else {
      renderSharedDocsList();
    }
  }

  $("#sdoc-tab-room").addEventListener("click", () => {
    sdocState.scope = "room";
    sdocState.activeId = null;
    sdocState.importing = false;
    loadSharedDocs();
  });
  $("#sdoc-tab-global").addEventListener("click", () => {
    sdocState.scope = "global";
    sdocState.activeId = null;
    sdocState.importing = false;
    loadSharedDocs();
  });
  $("#sdoc-list").addEventListener("click", (e) => {
    const btn = e.target.closest(".sdoc-item");
    if (!btn) return;
    const doc = sdocState.docs.find((d) => d.id === btn.dataset.docId);
    if (doc) showSharedDocForm(doc);
  });
  $("#sdoc-btn-new").addEventListener("click", () => showSharedDocForm(null));
  $("#sdoc-btn-save").addEventListener("click", async () => {
    const name = $("#sdoc-name").value.trim();
    if (!name) {
      $("#sdoc-status").textContent = "请填写名称";
      return;
    }
    const payload = {
      scope: sdocState.scope,
      room_id: sdocState.scope === "room" ? (state.currentRoomId || "") : "",
      name,
      mode: $("#sdoc-mode").value,
      description: $("#sdoc-desc").value.trim(),
      content: $("#sdoc-content").value,
    };
    $("#sdoc-status").textContent = "保存中...";
    try {
      const res = sdocState.creating
        ? await fetchJson("/api/shared-docs", { method: "POST", body: JSON.stringify(payload) })
        : await fetchJson(`/api/shared-docs/${encodeURIComponent(sdocState.activeId)}`, {
            method: "PUT",
            body: JSON.stringify(payload),
          });
      $("#sdoc-status").textContent = "已保存";
      await loadSharedDocs(res.doc.id);
    } catch (err) {
      $("#sdoc-status").textContent = `保存失败：${err.message}`;
    }
  });
  $("#sdoc-btn-delete").addEventListener("click", async () => {
    if (!sdocState.activeId || !confirm("确定删除这篇共享文档 / Skill？")) return;
    await fetchJson(`/api/shared-docs/${encodeURIComponent(sdocState.activeId)}`, { method: "DELETE" });
    sdocState.activeId = null;
    await loadSharedDocs();
  });
  $("#sdoc-btn-copy-ref").addEventListener("click", () => {
    const tag = $("#sdoc-ref-tag").textContent;
    if (tag && navigator.clipboard) {
      navigator.clipboard.writeText(tag);
      $("#sdoc-status").textContent = `已复制 ${tag}`;
    }
  });
  $("#sdoc-btn-versions").addEventListener("click", async () => {
    const box = $("#sdoc-versions-box");
    if (!box.hidden) {
      box.hidden = true;
      return;
    }
    if (!sdocState.activeId) return;
    const data = await fetchJson(`/api/shared-docs/${encodeURIComponent(sdocState.activeId)}/versions`);
    const vers = data.versions || [];
    box.innerHTML = vers.length
      ? vers
          .map(
            (v) =>
              `<div class="sdoc-ver-row"><span>v${v.revision} · ${escapeHtml(v.updated_by || "human")} · ${formatTime(v.created_at)}</span>` +
              `<button type="button" class="btn-link" data-restore-rev="${v.revision}">回退到此版</button></div>`
          )
          .join("")
      : '<div class="sdoc-muted">暂无历史版本</div>';
    box.hidden = false;
  });
  $("#sdoc-versions-box").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-restore-rev]");
    if (!btn || !sdocState.activeId) return;
    const rev = Number(btn.dataset.restoreRev);
    const res = await fetchJson(`/api/shared-docs/${encodeURIComponent(sdocState.activeId)}/restore/${rev}`, { method: "POST" });
    $("#sdoc-status").textContent = `已回退至 v${rev}`;
    await loadSharedDocs(res.doc.id);
  });
  $("#sdoc-btn-import").addEventListener("click", async () => {
    sdocState.importing = true;
    $("#sdoc-empty").hidden = true;
    $("#sdoc-form").hidden = true;
    $("#sdoc-import-pane").hidden = false;
    const listEl = $("#sdoc-import-list");
    listEl.innerHTML = '<div class="sdoc-muted">正在扫描本机 Claude / Codex / Antigravity / .agents 的 Skill 目录...</div>';
    try {
      const data = await fetchJson("/api/local-skills");
      const skills = data.skills || [];
      if (!skills.length) {
        listEl.innerHTML = '<div class="sdoc-muted">未在本机 ~/.claude/skills、~/.codex/skills、~/.gemini/antigravity/skills 或 ~/.agents/skills 下发现 SKILL.md。</div>';
        return;
      }
      listEl.innerHTML = skills
        .map(
          (s) =>
            `<div class="sdoc-import-card"><div class="sdoc-import-info">` +
            `<strong>${escapeHtml(s.name)}</strong> <span class="sdoc-badge">${escapeHtml(s.source_label)}</span>` +
            `<p>${escapeHtml(s.description || s.path)}</p></div>` +
            `<button type="button" class="btn-secondary" data-import-skill="${escapeHtml(s.id)}">导入到${sdocState.scope === "global" ? "全局库" : "当前房间"}</button></div>`
        )
        .join("");
    } catch (err) {
      listEl.innerHTML = `<div class="sdoc-muted">扫描失败：${escapeHtml(err.message)}</div>`;
    }
  });
  $("#sdoc-import-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-import-skill]");
    if (!btn) return;
    btn.disabled = true;
    btn.textContent = "导入中...";
    try {
      const res = await fetchJson("/api/local-skills/import", {
        method: "POST",
        body: JSON.stringify({
          skill_id: btn.dataset.importSkill,
          scope: sdocState.scope,
          room_id: sdocState.scope === "room" ? (state.currentRoomId || "") : "",
          mode: "skill",
        }),
      });
      sdocState.importing = false;
      await loadSharedDocs(res.doc.id);
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "重试导入";
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || roomDetails.matches(":popover-open") || journal.open || settings.open || announcementDialog.open || newRoomDialog.open || rosterDialog.open) return;
    if (!$("#character-modal").classList.contains("hidden")) closeModal();
    else if (!roster.hidden) {
      showMembers(false);
      toggle.focus();
    } else setDrawer();
  });

  loadAll().then(connectWs);
})();
