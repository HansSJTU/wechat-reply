(() => {
  const header = document.querySelector(".top");
  const menu = header.querySelector(".menu");
  const links = [...header.querySelectorAll("nav a")];
  const sections = [...document.querySelectorAll(".scene")];
  const captions = sections.map(section => section.querySelector(".copy"));
  const steps = [...document.querySelectorAll(".pages a")];
  const play = document.querySelector(".play");
  const stage = document.getElementById("stage");
  const controls = document.getElementById("play");
  const install = document.getElementById("install");
  const narrow = matchMedia("(max-width: 780px)");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const compact = matchMedia("(max-width: 780px), (max-aspect-ratio: 9/11)");
  const current = document.getElementById("current");

  function showMenu(open) {
    header.classList.toggle("open", open);
    menu.setAttribute("aria-expanded", open);
  }
  menu.onclick = () => showMenu(!header.classList.contains("open"));
  document.addEventListener("click", e => {
    if (!menu.contains(e.target)) showMenu(false);
  });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && header.classList.contains("open")) {
      showMenu(false);
      menu.focus();
    }
  });
  function pause(still) {
    document.documentElement.classList.toggle("still", still);
    window.dispatchEvent(new Event("motionchange"));
  }
  reduced.addEventListener("change", () => pause(reduced.matches));
  pause(reduced.matches);

  let chapter = -1, active = 0;
  function highlight() {
    const stride = sections[1].offsetTop - sections[0].offsetTop;
    const progress = Math.min(steps.length - 1, Math.max(0, scrollY / stride));
    const step = Math.round(progress);
    // A caption fades on its way out: at the header, or on a narrow screen as it climbs into the artwork.
    const [gone, over] = compact.matches ? [.46, .36] : [1, .15];
    captions.forEach((copy, i) => {
      const seen = Math.min(1, Math.max(0, (gone - progress + i) / over));
      copy.style.opacity = seen;
      copy.style.pointerEvents = seen ? "" : "none";
    });
    const atEnd = scrollY + innerHeight >= document.documentElement.scrollHeight - 2;
    const nav = atEnd || install.getBoundingClientRect().top < innerHeight * .48 ? 3 :
      play.getBoundingClientRect().top < innerHeight * .48 ? 2 : step ? 1 : 0;
    header.classList.toggle("solid", scrollY > 26);
    // On a phone the demo is as tall as the screen allows, header strip included.
    const demo = stage.getBoundingClientRect(), strip = header.offsetHeight;
    header.classList.toggle("away", narrow.matches && demo.top < strip && demo.bottom > strip);
    if (active !== nav) {
      links[active]?.removeAttribute("aria-current");
      links[nav].setAttribute("aria-current", "location");
      active = nav;
    }
    if (step !== chapter) {
      steps[Math.max(0, chapter)].removeAttribute("aria-current");
      steps[step].setAttribute("aria-current", "step");
      current.textContent = String(step + 1).padStart(2, "0");
      chapter = step;
    }
  }
  addEventListener("scroll", highlight, {passive: true});
  addEventListener("resize", highlight);
  highlight();

  // A restored pixel offset can land in the wrong section after a layout change.
  // Follow the demo on resize only if the reader was at its anchor.
  const alignDemo = () => controls.scrollIntoView({block: "start", behavior: "instant"});
  const demoOffset = () => scrollY + controls.getBoundingClientRect().top - parseFloat(getComputedStyle(controls).scrollMarginTop);
  let target = demoOffset(), width = innerWidth;
  addEventListener("pageshow", event => {
    if (event.persisted || location.hash !== "#play") return;
    requestAnimationFrame(alignDemo);
  });
  addEventListener("resize", () => {
    const atDemo = Math.abs(scrollY - target) < 24;
    if (atDemo && (innerWidth !== width || innerWidth > 780)) alignDemo();
    target = demoOffset();
    width = innerWidth;
  });

  const command = document.getElementById("command");
  const requirements = document.getElementById("requirements");
  const template = id => document.getElementById(id).content.textContent;
  const env = {
    mac: [command.textContent, requirements.textContent],
    linux: [template("linux"), "Linux 测试版，支持 x86_64 和 aarch64，需 glibc ≥ 2.36，并先装好 Node.js 24.16 或更新版本。"],
    docker: [template("docker"), "需安装 Docker Compose，支持 x86-64 和 ARM64。"]
  };
  const copy = document.getElementById("copy");
  const label = copy.querySelector("span");
  const buttons = document.querySelectorAll("[data-env]");
  let timer;
  for (const b of buttons) b.onclick = () => {
    for (const other of buttons) other.setAttribute("aria-pressed", b === other);
    [command.textContent, requirements.textContent] = env[b.dataset.env];
    label.textContent = "";
    delete copy.dataset.done;
  };
  copy.onclick = async () => {
    clearTimeout(timer);
    try {
      await navigator.clipboard.writeText(command.textContent);
      label.textContent = "已复制";
      copy.dataset.done = "";
    } catch {
      window.getSelection().selectAllChildren(command);
      label.textContent = "请手动复制";
    }
    timer = setTimeout(() => { label.textContent = ""; delete copy.dataset.done; }, 2200);
  };
})();
