const menu = document.querySelector('.menu');
const mast = menu.closest('nav');
menu.hidden = false;

function collapseMenu() {
  menu.setAttribute('aria-expanded', 'false');
}
menu.addEventListener('click', () => {
  menu.setAttribute('aria-expanded', String(menu.getAttribute('aria-expanded') !== 'true'));
});
document.addEventListener('click', event => {
  if (!menu.contains(event.target)) collapseMenu();
});
mast.addEventListener('focusout', event => {
  if (!mast.contains(event.relatedTarget)) collapseMenu();
});
mast.addEventListener('keydown', event => {
  if (event.key === 'Escape' && menu.getAttribute('aria-expanded') === 'true') {
    collapseMenu();
    menu.focus();
  }
});

// Let ordinary links handle direct visits, modifier clicks and older browsers.
document.querySelectorAll('[data-dialog]').forEach(trigger => {
  const dialog = document.getElementById(trigger.dataset.dialog);
  if (!dialog.showModal) return;
  const video = dialog.querySelector('video');
  trigger.setAttribute('aria-haspopup', 'dialog');
  trigger.addEventListener('click', event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    dialog.showModal();
    if (video.dataset.poster) video.poster = video.dataset.poster;
    video.play().catch(() => {}); // Native controls remain available.
  });
  dialog.addEventListener('click', event => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener('close', () => {
    video.pause();
    video.currentTime = 0;
  });
});

// The short replay uses the same three stills as the manual controls.
const frames = document.querySelectorAll('.stills img');
const stops = document.querySelector('.stops');
const buttons = stops.querySelectorAll('button');
const find = document.querySelector('.find');
let replay;
function showFrame(index, playing = false) {
  clearTimeout(replay);
  frames.forEach((frame, i) => {
    frame.hidden = i !== index;
    buttons[i].setAttribute('aria-pressed', String(i === index));
  });
  const advance = playing && index < frames.length - 1;
  find.querySelector('span').textContent = advance ? 'Stop' : 'Try Find';
  find.setAttribute('aria-label', advance ? 'Stop replay' : 'Try Find – replay the search frames');
  replay = advance ? setTimeout(() => showFrame(index + 1, true), 1200) : null;
}
buttons.forEach((button, index) => button.addEventListener('click', () => showFrame(index)));
find.addEventListener('click', () => {
  if (replay) showFrame(Array.from(frames).findIndex(frame => !frame.hidden));
  else showFrame(0, true);
});
stops.hidden = find.hidden = false;

// Existing links to research and release notes should still open the content.
function openSection() {
  const section = document.getElementById(location.hash.slice(1));
  if (section?.matches('details')) section.open = true;
}
window.addEventListener('hashchange', openSection);
openSection();

document.querySelectorAll('details video').forEach(video => {
  const details = video.closest('details');
  details.addEventListener('toggle', () => {
    if (!details.open) video.pause();
  });
});
