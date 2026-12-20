(() => {
  const header = document.querySelector(".top");
  const menu = header.querySelector(".menu");
  const links = [...header.querySelectorAll("nav a")];
  const sections = [...document.querySelectorAll(".scene")];
  const steps = [...document.querySelectorAll(".pages a")];
  const explore = document.querySelector(".explore");
  const play = document.querySelector(".play");
  const controls = document.getElementById("play");
  const install = document.getElementById("install");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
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
    const height = sections[0].offsetHeight;
    const progress = Math.max(0, scrollY / height);
    const step = Math.min(steps.length - 1, Math.round(progress));
    const atEnd = scrollY + innerHeight >= document.documentElement.scrollHeight - 2;
    const nav = atEnd || install.getBoundingClientRect().top < innerHeight * .48 ? 3 :
      play.getBoundingClientRect().top < innerHeight * .48 ? 2 : step ? 1 : 0;
    header.classList.toggle("solid", scrollY > 26);
    if (active !== nav) {
      links[active]?.removeAttribute("aria-current");
      links[nav].setAttribute("aria-current", "location");
      active = nav;
    }
    if (step !== chapter) {
      sections.forEach((section, i) => {
        section.classList.toggle("active", i === step);
      });
      steps[Math.max(0, chapter)].removeAttribute("aria-current");
      steps[step].setAttribute("aria-current", "step");
      current.textContent = String(step + 1).padStart(2, "0");
      explore.href = steps[step + 1]?.hash || "#play";
      chapter = step;
    }
    // Keep the active caption registered to the sticky artwork. The last
    // chapter leaves the screen with it when the live demo scrolls in.
    const delta = Math.min(progress, sections.length - 1) - step;
    sections[step].firstElementChild.style.transform = "translateY(" + (height * delta) + "px)";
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
  const shell = command.textContent;
  const env = {
    mac: [shell, requirements.textContent],
    linux: [shell, "Linux 测试版，支持 x86_64 和 aarch64，需 glibc ≥ 2.36。"],
    docker: [document.getElementById("docker").content.textContent, "需安装 Docker Compose，支持 x86-64 和 ARM64。请在新目录下运行。"]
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
