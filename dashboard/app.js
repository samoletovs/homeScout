"use strict";

async function loadListings() {
  const status = document.getElementById("status");
  const board = document.getElementById("listings");
  try {
    const response = await fetch("/listings", { cache: "no-store" });
    const type = response.headers.get("Content-Type") || "";
    if (!type.startsWith("text/html")) {
      throw new Error(`HTTP ${response.status}`);
    }
    // server.py renders this fragment (cards, empty or API-error state) and
    // HTML-escapes every listing value, so it is safe to insert as markup.
    board.innerHTML = await response.text();
    status.hidden = true;
  } catch (error) {
    status.textContent =
      `Could not load listings: the local dashboard server did not respond (${error.message}).`;
    status.classList.add("state-error");
    status.setAttribute("role", "alert");
  }
}

loadListings();
