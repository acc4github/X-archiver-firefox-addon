// local-ui.js — runs on the local archive page (http://127.0.0.1:5000)
// Adds a button that asks the background script to export cookies for yt-dlp.

(function () {
  function addButton() {
    const controls = document.querySelector(".controls");
    if (!controls || document.getElementById("save-cookies-btn")) return;

    const btn = document.createElement("button");
    btn.id = "save-cookies-btn";
    btn.type = "button";
    btn.textContent = "Save Cookies for Sensitive Media";
    btn.title = "Export current x.com cookies to cookies.txt for yt-dlp";
    btn.style.marginLeft = "8px";

    btn.addEventListener("click", async () => {
      const original = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Saving…";

      try {
        const response = await browser.runtime.sendMessage({ action: "export-cookies" });
        if (response && response.ok) {
          btn.textContent = `Saved (${response.count})`;
          setTimeout(() => {
            btn.textContent = original;
            btn.disabled = false;
          }, 2500);
        } else {
          alert(response?.error || "Failed to save cookies");
          btn.textContent = original;
          btn.disabled = false;
        }
      } catch (err) {
        alert("Could not talk to the extension. Is it loaded and reloaded after the update?");
        console.error(err);
        btn.textContent = original;
        btn.disabled = false;
      }
    });

    controls.appendChild(btn);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", addButton);
  } else {
    addButton();
  }

  // In case the header is re-rendered (unlikely, but safe)
  const obs = new MutationObserver(addButton);
  obs.observe(document.body, { childList: true, subtree: true });
})();
