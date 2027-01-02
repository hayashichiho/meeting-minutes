import { initializeMeeting } from "./meeting.js";
import { initializeMinutes } from "./minutes.js";

const theme = new URLSearchParams(window.location.search).get("theme");
if (theme === "light" || theme === "dark") {
  document.documentElement.dataset.theme = theme;
}

const tabs = document.querySelectorAll("[data-tab]");

for (const tab of tabs) {
  tab.addEventListener("click", () => {
    for (const button of tabs) {
      const selected = button === tab;
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
      document.getElementById(`sv-${button.dataset.tab}`).hidden = !selected;
    }
  });
  tab.setAttribute("aria-pressed", String(tab.classList.contains("active")));
}

initializeMeeting(initializeMinutes());
