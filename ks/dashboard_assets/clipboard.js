const copyButton = document.querySelector("[data-copy]");
if (copyButton) {
  const message = document.querySelector(".copy-status");
  const fallback = document.querySelector(".copy-fallback");
  copyButton.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(copyButton.dataset.copy);
      message.textContent = "Command copied.";
    } catch {
      fallback.open = true;
      message.textContent = "Скопируйте команду из деталей ниже.";
    }
  });
}
