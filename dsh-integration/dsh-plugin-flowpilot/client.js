window.__ModuleLoader__.load({
  id: 'dsh-plugin-flowpilot',
  factory(require) {
    const React = require('react');
    const h = React.createElement;

    const STYLE_ID = 'dsh-wa-apple-style';
    const CSS = `
.dsh-wa-launcher{
  position:fixed;right:24px;bottom:24px;z-index:2147483000;pointer-events:auto;
  display:inline-flex;align-items:center;justify-content:center;
  background:#0071e3;color:#fff;border:0;border-radius:999px;
  padding:12px 24px;
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","Segoe UI",system-ui,sans-serif;
  font-size:17px;font-weight:500;line-height:1.2;letter-spacing:-.01em;cursor:pointer;
  box-shadow:0 4px 14px rgba(0,113,227,.30);
  transition:background .5s cubic-bezier(.25,.1,.25,1),
    transform .5s cubic-bezier(.25,.1,.25,1),
    box-shadow .5s cubic-bezier(.25,.1,.25,1);
}
.dsh-wa-launcher:hover{background:#0077ed;transform:translateY(-2px);
  box-shadow:0 6px 20px rgba(0,113,227,.40)}
.dsh-wa-launcher:active{transform:scale(.96)}
.dsh-wa-launcher:focus-visible{outline:2px solid #0071e3;outline-offset:3px}
.dsh-wa-backdrop{
  position:fixed;inset:0;z-index:2147483001;pointer-events:auto;
  background:rgba(0,0,0,.28);
  -webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);
  display:flex;align-items:center;justify-content:center;padding:24px;
  animation:dsh-wa-fade .5s cubic-bezier(.25,.1,.25,1);
}
.dsh-wa-panel{
  width:min(1040px,94vw);height:min(820px,92vh);background:#fff;
  border-radius:24px;overflow:hidden;display:flex;flex-direction:column;
  box-shadow:0 20px 40px rgba(0,0,0,.08);
  animation:dsh-wa-rise .5s cubic-bezier(.25,.1,.25,1);
}
.dsh-wa-panel:focus{outline:none}
.dsh-wa-bar{
  display:flex;align-items:center;gap:16px;padding:16px 24px;
  border-bottom:1px solid #f0f0f2;background:rgba(255,255,255,.85);
  -webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px);
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","Segoe UI",system-ui,sans-serif;
}
.dsh-wa-title{font-size:17px;font-weight:600;color:#1d1d1f;letter-spacing:-.01em}
.dsh-wa-sub{font-size:12px;color:#86868b;margin-left:8px;font-weight:400;letter-spacing:.01em}
.dsh-wa-close{
  margin-left:auto;width:32px;height:32px;padding:0;border:0;border-radius:50%;
  background:#f5f5f7;color:#86868b;font-size:14px;line-height:1;cursor:pointer;
  transition:background .5s cubic-bezier(.25,.1,.25,1),
    color .5s cubic-bezier(.25,.1,.25,1),
    transform .5s cubic-bezier(.25,.1,.25,1);
}
.dsh-wa-close:hover{background:#e8e8ed;color:#1d1d1f}
.dsh-wa-close:active{transform:scale(.94)}
.dsh-wa-close:focus-visible{outline:2px solid #0071e3;outline-offset:2px}
.dsh-wa-frame{border:0;width:100%;flex:1;background:#f5f5f7;display:block}
@keyframes dsh-wa-fade{from{opacity:0}to{opacity:1}}
@keyframes dsh-wa-rise{from{opacity:0;transform:translateY(10px) scale(.99)}to{opacity:1;transform:none}}
@media (max-width:700px){
  .dsh-wa-backdrop{padding:12px}
  .dsh-wa-panel{width:calc(100vw - 24px);height:calc(100vh - 24px)}
  .dsh-wa-sub{display:none}
}
@media (prefers-reduced-motion:reduce){
  .dsh-wa-launcher,.dsh-wa-backdrop,.dsh-wa-panel,.dsh-wa-close{
    animation-duration:.01ms !important;transition-duration:.01ms !important;
  }
}
`;

    if (!document.getElementById(STYLE_ID)) {
      const style = document.createElement('style');
      style.id = STYLE_ID;
      style.textContent = CSS;
      document.head.appendChild(style);
    }

    function FloatingAssistant() {
      const [open, setOpen] = React.useState(false);
      const launcherRef = React.useRef(null);
      const closeRef = React.useRef(null);
      const panelRef = React.useRef(null);
      const hasOpened = React.useRef(false);

      React.useEffect(() => {
        if (open) {
          hasOpened.current = true;
          const timer = setTimeout(() => {
            if (panelRef.current) panelRef.current.focus({preventScroll: true});
          }, 0);
          return () => clearTimeout(timer);
        }
        if (hasOpened.current && launcherRef.current) {
          hasOpened.current = false;
          launcherRef.current.focus();
        }
      }, [open]);

      React.useEffect(() => {
        if (!open) return;
        const onKey = (event) => {
          if (event.key === 'Escape') setOpen(false);
        };
        document.addEventListener('keydown', onKey);
        return () => document.removeEventListener('keydown', onKey);
      }, [open]);

      return h(React.Fragment, null,
        h('button', {
          ref: launcherRef,
          className: 'dsh-wa-launcher',
          onClick: () => setOpen((value) => !value),
          'aria-expanded': open,
          'aria-haspopup': 'dialog',
          title: '打开FlowPilot控制台',
        }, 'FlowPilot'),
        open ? h('div', {
          className: 'dsh-wa-backdrop',
          onClick: (event) => {
            if (event.target === event.currentTarget) setOpen(false);
          },
        }, h('div', {
          ref: panelRef,
          tabIndex: -1,
          className: 'dsh-wa-panel',
          role: 'dialog',
          'aria-modal': 'true',
          'aria-label': 'FlowPilot',
          onKeyDown: (event) => {
            if (event.key === 'Tab' && document.activeElement === panelRef.current) {
              event.preventDefault();
              if (closeRef.current) closeRef.current.focus();
            }
          },
        },
          h('div', { className: 'dsh-wa-bar' },
            h('div', null,
              h('span', { className: 'dsh-wa-title' }, 'FlowPilot'),
              h('span', { className: 'dsh-wa-sub' }, '待办 · 追踪 · 摘要 · 附件')
            ),
            h('button', {
              ref: closeRef,
              className: 'dsh-wa-close',
              onClick: () => setOpen(false),
              'aria-label': '关闭',
            }, '✕')
          ),
          h('iframe', {
            src: '/api/flowpilot?op=ui',
            title: 'FlowPilot控制台',
            className: 'dsh-wa-frame',
            sandbox: 'allow-scripts allow-same-origin allow-forms allow-modals',
          })
        )) : null
      );
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.slots.inject('shell.overlay', () => ctx.slots.register({
          name: 'shell.overlay',
          id: 'flowpilot-overlay',
          order: 100,
        }, FloatingAssistant));
      },
    };
  },
});
