/**
 * Page shortcuts listen on document or window, so they also hear keys pressed
 * in a dialog on top of the page. `defaultPrevented` covers Escape: the dialog
 * handles it first and may be gone from the DOM by the time the page hears it.
 */
export function shortcutBlocked(event: KeyboardEvent) {
  return event.defaultPrevented || document.querySelector('[aria-modal="true"]') !== null;
}
