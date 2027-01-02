import { initializeMeeting } from "./meeting.js";
import { initializeMinutes } from "./minutes.js";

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

initializeMeeting();
initializeMinutes();
