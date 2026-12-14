"use strict";

function detectPlatform(nav) {
  const agent = nav.userAgent || "";
  const value = nav.userAgentData?.platform || nav.platform || agent;
  if (/android|iphone|ipad|mobile/i.test(agent)) return null;
  if (/win/i.test(value)) return "windows";
  if (/linux/i.test(value) && !/cros/i.test(agent)) return "linux";
  return null;
}

async function detectedTarget(nav) {
  const os = detectPlatform(nav);
  if (!os) return null;
  const hints = await nav.userAgentData?.getHighEntropyValues?.(["architecture"]).catch(() => null);
  const description = hints?.architecture || nav.platform || "";
  return `${os}-${/arm|aarch64/i.test(description) ? "arm64" : "x64"}`;
}

function platformLabel(platform) {
  return platform.replace(/^windows/, "Windows").replace(/^linux/, "Linux")
    .replace(/-x64$/, " x64").replace(/-arm64$/, " ARM64");
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function packageCard(item, version, withChecksum) {
  const title = item.app === "coordinator" ? "Coordinator" : "Worker";
  const extension = item.url.endsWith(".zip") ? "ZIP" : "TAR.GZ";
  const card = node("article", null, "package");
  const heading = node("div");
  const role = item.app === "coordinator" ? "Runs the search, stores results and hands out trials."
    : "Runs trials on this machine using its CPUs, GPUs or WSL2.";
  heading.append(node("h3", `TrialFleet ${title}`), node("p", role),
    node("p", `v${version} · ${extension} · ${(item.size / 1048576).toFixed(1)} MB`));
  const link = node("a", "Download", "download");
  const url = new URL(item.url, document.baseURI);
  const localPreview = location.protocol === "file:" && url.protocol === "file:";
  const localHttp = url.origin === location.origin && url.protocol === "http:";
  if ((!localPreview && !localHttp && url.protocol !== "https:") || url.username || url.password) {
    throw new Error("Download URL must use HTTPS");
  }
  link.href = url.href;
  if (localPreview || url.origin === location.origin) link.download = "";
  link.setAttribute("aria-label", `Download ${title} for ${platformLabel(item.platform)}`);
  card.append(heading, link);
  if (withChecksum) {
    const details = node("details");
    details.append(node("summary", "SHA-256 checksum"), node("code", item.sha256));
    card.append(details);
  }
  return card;
}

async function showDownloads() {
  const platform = document.getElementById("platform");
  const all = document.getElementById("downloads");
  const suggested = document.getElementById("suggested");
  try {
    const target = await detectedTarget(navigator);
    let release = window.TRIALFLEET_RELEASE || window.PPA_RELEASE;
    if (!release) {
      const response = await fetch("releases.json");
      if (!response.ok) throw new Error("Release manifest is unavailable");
      release = await response.json();
    }
    const { downloads, version } = release;
    const matches = downloads.filter(item => item.platform === target);
    platform.textContent = matches.length ? `Recommended for ${platformLabel(target)}` : "Windows and Linux builds";
    if (suggested) {
      if (matches.length) {
        for (const item of matches) suggested.append(packageCard(item, version, false));
      } else {
        suggested.append(node("p", "Choose a desktop build on the all-downloads page.", "empty"));
      }
    }
    if (all) {
      for (const target of [...new Set(downloads.map(item => item.platform))]) {
        const group = node("section", null, "platform-group");
        group.append(node("h2", platformLabel(target)));
        for (const item of downloads.filter(item => item.platform === target)) {
          group.append(packageCard(item, version, true));
        }
        all.append(group);
      }
    }
  } catch {
    platform.textContent = "Packages aren't published on this site yet. ";
    const link = node("a", "Run from source on GitHub");
    link.href = "https://github.com/Mazen91235/TrialFleet#quickstart";
    platform.append(link);
  }
}

if (typeof module !== "undefined") module.exports = { detectPlatform, detectedTarget, platformLabel };
if (typeof document !== "undefined") showDownloads();
