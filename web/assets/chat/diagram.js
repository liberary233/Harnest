mermaid.initialize({
  startOnLoad: false,
  securityLevel: "strict",
  maxTextSize: 30000,
  suppressErrorRendering: true,
});
addEventListener(
  "message",
  async (e) => {
    if (e.source !== parent || typeof e.data !== "string") return;
    const el = document.getElementById("diagram");
    try {
      const result = await mermaid.render("chart", e.data);
      el.innerHTML = result.svg;
    } catch {
      el.textContent = "图表无法解析，请检查 Mermaid 源码。";
    }
  },
  { once: true },
);
