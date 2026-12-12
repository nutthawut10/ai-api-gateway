(() => {
  if (!window.location.hash.includes('ai_wake=1')) return;

  // Clear flag immediately so manual refresh won't re-trigger
  try {
    const clean = window.location.href.replace(/#ai_wake=1(&|$)/, (m, g1) => (g1 ? '#' : '')).replace(/[&#]ai_wake=1/, '');
    history.replaceState(null, '', clean);
  } catch (_) {}

  const BANNER_ID = 'ai-gw-autowake-banner';
  function showBanner(msg, ok = true) {
    let el = document.getElementById(BANNER_ID);
    if (!el) {
      el = document.createElement('div');
      el.id = BANNER_ID;
      el.style.cssText = [
        'position:fixed', 'top:12px', 'right:16px', 'z-index:999999',
        'padding:10px 14px', 'border-radius:10px',
        'font:500 13px/1.4 system-ui,-apple-system,sans-serif',
        'box-shadow:0 6px 20px rgba(0,0,0,0.18)',
        'transition:opacity 0.3s ease',
      ].join(';');
      document.body.appendChild(el);
    }
    el.style.background = ok ? '#111827' : '#7f1d1d';
    el.style.color = '#f9fafb';
    el.textContent = `AI Gateway: ${msg}`;
  }

  function clickByText(selectors, patterns) {
    for (const sel of selectors) {
      const nodes = document.querySelectorAll(sel);
      for (const node of nodes) {
        const txt = (node.textContent || '').replace(/\s+/g, ' ').trim();
        if (!txt) continue;
        if (patterns.some((re) => re.test(txt))) {
          node.click();
          return true;
        }
      }
    }
    return false;
  }

  function dispatchRunAllHotkey() {
    const ev = new KeyboardEvent('keydown', {
      key: 'F9',
      code: 'F9',
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    document.body.dispatchEvent(ev);
    document.dispatchEvent(ev);
  }

  function tryAcceptWarningDialog() {
    return clickByText(
      ['mwc-button', 'paper-button', 'button', '[role="button"]'],
      [/^Run anyway$/i, /^เรียกใช้ต่อไป$/i, /^ต่อไป$/i]
    );
  }

  function tryRunAllMenu() {
    const opened = clickByText(
      ['#runtime-menu-button', '.goog-menu-button', '[role="menuitem"]', 'button'],
      [/^Runtime$/i, /^รันไทม์$/i]
    );
    if (!opened) return false;
    setTimeout(() => {
      clickByText(
        ['.goog-menuitem', '[role="menuitem"]', 'button'],
        [/^Run all\b/i, /^เรียกใช้ทั้งหมด\b/i]
      );
      setTimeout(tryAcceptWarningDialog, 1500);
      setTimeout(tryAcceptWarningDialog, 4000);
    }, 350);
    return true;
  }

  showBanner('กำลังรอ Google Colab โหลดเสร็จ...');

  let attempts = 0;
  const maxAttempts = 60; // ~60s
  const timer = setInterval(() => {
    attempts += 1;
    const ready = Boolean(
      document.querySelector('#runtime-menu-button') ||
      document.querySelector('colab-connect-button') ||
      document.querySelector('.cell')
    );

    if (!ready) {
      if (attempts >= maxAttempts) {
        clearInterval(timer);
        showBanner('หมดเวลารอโหลด Colab กรุณากด Runtime → Run all ด้วยตนเอง', false);
      }
      return;
    }

    clearInterval(timer);
    showBanner('กำลังสั่ง Run all อัตโนมัติ...');

    setTimeout(() => {
      const ok = tryRunAllMenu();
      if (!ok) {
        dispatchRunAllHotkey();
      }
      setTimeout(tryAcceptWarningDialog, 2500);
      setTimeout(tryAcceptWarningDialog, 6000);
      showBanner('ส่งคำสั่ง Run all แล้ว (กำลังเชื่อมต่อ GPU...)');
      setTimeout(() => {
        const el = document.getElementById(BANNER_ID);
        if (el) el.style.opacity = '0';
        setTimeout(() => el && el.remove(), 400);
      }, 12000);
    }, 2500);
  }, 1000);
})();
