// Share only the public canonical URL. Never forward a visitor's query string.
const share = document.querySelector("#share");
const message = document.querySelector("#message");
const url = document.querySelector('link[rel="canonical"]').href;
share.textContent = navigator.share ? "Share demo" : "Copy link";
share.hidden = false;
share.addEventListener("click", async () => {
  message.textContent = "";
  if (navigator.share) {
    try {
      await navigator.share({ title: "OpenPetCam", url });
      window.track?.("demo_share_opened", { method: "native" });
      return;
    } catch (error) {
      if (error.name === "AbortError") return;
    }
  }
  try {
    await navigator.clipboard.writeText(url);
    message.textContent = "Demo link copied";
    window.track?.("demo_link_copied");
  } catch {
    message.textContent = url;
  }
});
