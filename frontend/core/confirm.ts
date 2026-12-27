export function confirmAction(message: string, label: string): Promise<boolean> {
  const dialog = document.createElement("dialog");
  dialog.setAttribute("aria-label", message);
  const text = document.createElement("p");
  text.textContent = message;
  const actions = document.createElement("div");
  actions.style.cssText = "display:flex;justify-content:flex-end;gap:1rem";
  const accept = document.createElement("button");
  const cancel = document.createElement("button");
  accept.type = cancel.type = "button";
  accept.textContent = label;
  cancel.textContent = "キャンセル";
  cancel.autofocus = true;
  actions.append(accept, cancel);
  dialog.append(text, actions);
  document.body.append(dialog);
  return new Promise((resolve) => {
    function finish(value: boolean) {
      dialog.close?.();
      dialog.remove();
      resolve(value);
    }
    accept.onclick = () => finish(true);
    cancel.onclick = () => finish(false);
    dialog.oncancel = (event) => {
      event.preventDefault();
      finish(false);
    };
    dialog.onclose = () => {
      dialog.remove();
      resolve(false);
    };
    if (dialog.showModal) dialog.showModal();
    else dialog.open = true;
    cancel.focus();
  });
}
