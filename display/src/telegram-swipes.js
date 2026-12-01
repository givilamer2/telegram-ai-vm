/* Keep Telegram's content swipe from minimizing/closing the board while the
   user is panning or zooming a theme. Bot API 7.7+; older clients ignore it.
   Telegram still allows closing by swiping the Mini App header. */
(() => {
  'use strict';
  const tg = window.Telegram && window.Telegram.WebApp;
  if (!tg) return;
  const apply = () => {
    try {
      if (typeof tg.disableVerticalSwipes === 'function') tg.disableVerticalSwipes();
    } catch (_) {}
  };
  apply();
  window.addEventListener('load', apply, {once: true});
})();
