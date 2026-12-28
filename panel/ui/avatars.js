// People and groups by their WeChat picture, over initials that show until it is there (and when there is none).

// Contacts-style monograms. Skip account handles and parenthesized notes.
function chatInitials(name) {
  const display = String(name || "").trim().split(/[（(]/, 1)[0];
  if (/^wxid_|@(?:chatroom|im\.wechat|im\.bot)$/i.test(display)) return "";
  const words = display.normalize().match(/\p{L}+/gu);
  if (!words) return "";
  const first = [...words[0]][0], last = [...words.at(-1)][0];
  const pair = words.length > 1 && /^\p{Script=Latin}{2}$/u.test(first + last);
  return (pair ? first + last : first).toUpperCase();
}

const CONTACT_SILHOUETTE = _svg('<circle cx="12" cy="8" r="4.5"/><path d="M3.5 19.5c1.4-3.2 4.4-5 8.5-5s7.1 1.8 8.5 5a11.4 11.4 0 0 1-17 0Z"/>', 24);

const avatarFace = name => esc(chatInitials(name)) || CONTACT_SILHOUETTE;
// `id`: the WeChat ID whose picture it is, "" for initials only
function avatarHtml(id, name) {
  const style = ([...chatInitials(name)].length > 1 ? " pair" : "") + (/@(?:im\.)?chatroom$/.test(id || "") ? " group" : "");
  return `<span class="chat-avatar${style}" aria-hidden="true">${avatarFace(name)}${avatarImg(id)}</span>`;
}

// The panel answers 404 while it fetches a picture (panel/avatars.py). All places that show a person wait together:
// one timer asks again, and the picture appears in every one of them at once.
const AVATAR_RETRY_MS = [1500, 3000, 6000, 12000, 30000];
const avatarWaits = new Map();  // ID -> {tries, timer} while its picture is missing
const avatarUrl = id => "/avatar/" + encodeURIComponent(id);
function avatarImg(id) {
  if (!id) return "";
  return `<img class="avatar-img" data-avatar="${esc(id)}" src="${esc(avatarUrl(id))}" alt="" loading="lazy" draggable="false" onload="avatarLoaded(this)" onerror="avatarMissed(this)">`;
}
function avatarShow(id, src) {
  for (const el of document.querySelectorAll("img[data-avatar]"))
    if (el.dataset.avatar === id && !el.classList.contains("on")) el.src = src;
}
function avatarLoaded(img) {
  const id = img.dataset.avatar, wait = avatarWaits.get(id);
  img.classList.add("on");
  if (!wait) return;
  clearTimeout(wait.timer);
  avatarWaits.delete(id);
  avatarShow(id, img.src);
}
function avatarMissed(img) {
  const id = img.dataset.avatar, wait = avatarWaits.get(id) || { tries: 0, timer: 0 };
  avatarWaits.set(id, wait);
  if (wait.timer || wait.tries >= AVATAR_RETRY_MS.length) return;
  wait.timer = setTimeout(() => {
    wait.timer = 0;
    avatarShow(id, `${avatarUrl(id)}?n=${wait.tries}`);
  }, AVATAR_RETRY_MS[wait.tries++]);
}

// Whom a name in the memory belongs to: the member called that now, else the only one who ever was, by either half
// of 原名（群昵称） too. Two people by one name: neither, rather than the wrong face.
function memberIdByName(d, name) {
  if (!d.is_group) return name === d.name ? d.chat : "";
  const members = d.members || [], now = members.filter(m => m.name === name);
  const found = now.length ? now : members.filter(m => m.aka?.includes(name));
  return found.length === 1 ? found[0].id : "";
}
