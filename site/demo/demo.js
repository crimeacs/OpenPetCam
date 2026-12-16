// Share only the canonical watch page. Visitor query strings may contain private data.
const share = document.querySelector("#share");
const message = document.querySelector("#message");
const canonical = document.querySelector('link[rel="canonical"]').href;
const video = document.querySelector("#video");
const chapters = Array.from(document.querySelectorAll(".chapters a"));

async function copyLink(url) {
  try {
    await navigator.clipboard.writeText(url);
    message.textContent = "Link copied";
    window.track?.("demo_link_copied", { film: video.dataset.track });
  } catch {
    message.textContent = url;
  }
}

if (!navigator.share) share.textContent = chapters.length ? "Copy film link" : "Copy link";
share.hidden = false;
share.addEventListener("click", async () => {
  message.textContent = "";
  if (navigator.share) {
    try {
      await navigator.share({ title: document.title, url: canonical });
      window.track?.("demo_share_opened", { method: "native", film: video.dataset.track });
      return;
    } catch (error) {
      if (error.name === "AbortError") return;
    }
  }
  await copyLink(canonical);
});

if (chapters.length) {
  // Only the published chapter starts can enter a shared link.
  const offsets = chapters.map(link => Number(new URL(link.href).searchParams.get("t")));
  const chapterLink = document.querySelector("#chapter-link");
  let active = -1;

  function highlight(index) {
    if (index === active) return;
    chapters[active]?.removeAttribute("aria-current");
    chapters[index].setAttribute("aria-current", "time");
    active = index;
  }

  function seek(index) {
    video.currentTime = offsets[index];
    highlight(index);
  }

  function fromAddress() {
    const time = new URLSearchParams(location.search).get("t");
    const index = offsets.findIndex(offset => String(offset) === time);
    if (index >= 0) seek(index);
    else if (active >= 0) seek(0);
    else highlight(0);
  }

  chapters.forEach((link, index) => {
    link.addEventListener("click", event => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      if (link.href !== location.href) history.pushState(null, "", link.href);
      seek(index);
      video.play().catch(() => {}); // Native controls still work if playback needs another tap.
      if (video.getBoundingClientRect().top < 0) video.scrollIntoView({ block: "start" });
    });
  });

  chapterLink.hidden = false;
  chapterLink.addEventListener("click", () => copyLink(canonical + "?t=" + offsets[active]));
  video.addEventListener("timeupdate", () => {
    const index = offsets.findLastIndex(offset => video.currentTime >= offset);
    if (index >= 0) highlight(index);
  });
  window.addEventListener("popstate", fromAddress);
  fromAddress();
}
