"use strict";

(() => {
  const menu = document.querySelector(".menu");
  const links = document.getElementById("nav-links");
  if (menu && links) {
    menu.addEventListener("click", () => {
      const open = links.classList.toggle("open");
      menu.setAttribute("aria-expanded", String(open));
    });
    links.addEventListener("click", event => {
      if (event.target.closest("a")) {
        links.classList.remove("open");
        menu.setAttribute("aria-expanded", "false");
      }
    });
  }

  const revealed = document.querySelectorAll(".reveal");
  if ("IntersectionObserver" in window && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          entry.target.classList.add("visible");
          observer.unobserve(entry.target);
        }
      }
    }, { rootMargin: "0px 0px -8% 0px", threshold: 0.08 });
    revealed.forEach(element => observer.observe(element));
  } else {
    revealed.forEach(element => element.classList.add("visible"));
  }

  const tabs = [...document.querySelectorAll('.code-tabs [role="tab"]')];
  const select = tab => {
    for (const other of tabs) {
      const active = other === tab;
      other.setAttribute("aria-selected", String(active));
      other.tabIndex = active ? 0 : -1;
      document.getElementById(other.getAttribute("aria-controls")).hidden = !active;
    }
  };
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => select(tab));
    tab.addEventListener("keydown", event => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      const next = tabs[(index + step + tabs.length) % tabs.length];
      select(next);
      next.focus();
    });
  });

  const note = document.getElementById("hero-platform");
  if (note) {
    const value = navigator.userAgentData?.platform || navigator.platform || navigator.userAgent;
    const os = /android|iphone|ipad|mobile/i.test(navigator.userAgent) ? null
      : /win/i.test(value) ? "Windows" : /linux/i.test(value) ? "Linux" : null;
    const label = document.querySelector("#hero-download span");
    if (os && label) label.textContent = `Download for ${os}`;
    note.textContent = os ? `Free · ${os} detected · also on ${os === "Windows" ? "Linux" : "Windows"}`
      : "Free desktop apps for Windows and Linux";
  }
})();
