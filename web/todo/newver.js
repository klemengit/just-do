// "New version: reload" button. A new service worker takes over a page that was already controlled
// (after a release the first load still runs the old code). Never on the first install, never when the
// "Update app" button started the change (it reloads by itself); never reloads on its own.
const sw = navigator.serviceWorker;
const hadController = !!sw?.controller;

/** Set `newVersion.busy` to a function that is true while "Update app" runs. */
export const newVersion = { busy: () => false };

sw?.addEventListener('controllerchange', () => {
  if (!hadController || newVersion.busy() || document.getElementById('new-version')) return;
  const b = document.createElement('button');
  b.type = 'button';
  b.id = 'new-version';
  b.className = 'btn primary new-version';
  b.textContent = 'New version: reload';
  b.addEventListener('click', () => location.reload());
  document.body.append(b);
});
