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

// The panel answers 202 while a picture is still to be fetched and 404 when there is none (panel/avatars.py). All
// places that show a person wait together: one timer asks again, and the picture appears in every one at once.
const avatarWaits = new Map();  // ID -> the timer that asks for its picture again
const avatarUrl = id => "/avatar/" + encodeURIComponent(id);
function avatarImg(id) {
  if (!id) return "";
  return `<img class="avatar-img" data-avatar="${esc(id)}" src="${esc(avatarUrl(id))}" alt="" loading="lazy" draggable="false" onload="avatarLoaded(this)" onerror="avatarMissed(this)">`;
}
function avatarShow(id) {
  for (const el of document.querySelectorAll("img[data-avatar]"))
    if (el.dataset.avatar === id && !el.classList.contains("on")) el.src = avatarUrl(id);
}
function avatarLoaded(img) {
  const id = img.dataset.avatar;
  img.classList.add("on");
  if (!avatarWaits.has(id)) return;
  clearTimeout(avatarWaits.get(id));
  avatarWaits.delete(id);
  avatarShow(id);
}
function avatarMissed(img) {
  const id = img.dataset.avatar;
  if (!avatarWaits.has(id)) avatarAsk(id, 1500);
}
function avatarAsk(id, ms) {
  avatarWaits.set(id, setTimeout(async () => {
    const status = await fetch(avatarUrl(id)).then(r => r.status, () => 0);
    if (status === 202) return avatarAsk(id, Math.min(ms * 1.5, 10000));
    avatarWaits.delete(id);
    if (status === 200) avatarShow(id);
  }, ms));
}

// Whom a name in the memory belongs to: the only member who has ever had it, as a whole or as either half of
// 原名（群昵称）. Two people by one name, now or in the past: neither, rather than the wrong face.
function memberIdByName(d, name) {
  if (!d.is_group) return name === d.name ? d.chat : "";
  const found = (d.members || []).filter(m => m.aka?.includes(name));
  return found.length === 1 ? found[0].id : "";
}
