window.__ModuleLoader__.load({
  id: '@local/dsh-nexus-inspector',
  factory(require) {
    const React = require('react');
    const { createElement: h, useEffect, useRef, useState } = React;
    const slot = 'conversation.chat.turnTail';
    const panelSlot = 'sidebar.right.pane.tab';
    const panelId = '@local/dsh-nexus-inspector';
    const kind = 'nexus-saved-revision';
    const ns = 'nexusReceiptInspector';
    // BEGIN generated descriptor
    function createInspectorApi(z) {
      const pkg = '@local/dsh-nexus-inspector';
      const strict = (symbol, schema, owner = pkg) => ({ mode: 'strict', typeSymbol: `${owner}#${symbol}`, create: () => schema });
      const index = z.int().nonnegative();
      const id = z.string().min(1).max(128).regex(/^[A-Za-z0-9_.:-]+$/);
      const result = z.discriminatedUnion('status', [
        z.strictObject({ status: z.literal('unavailable') }),
        z.strictObject({
          status: z.literal('ok'), seq: index, originSeq: index, turn: z.int().positive(),
          memoryId: id, savedRevisionId: id, currentRevisionId: id, isCurrent: z.boolean(),
          content: z.string().max(65536),
        }),
      ]);
      return { package: pkg, descriptors: [{
        id: `${pkg}#nexusInspector/open`, service: 'nexusInspector', namespace: 'nexusInspector', method: 'open',
        invocation: { kind: 'direct' }, parameters: [
          { name: 'agent', wire: 'agentId', source: 'lookup', lookup: 'agent', codec: strict('SessionId', z.string().min(1), '@deepseek-ai/dsh-session/types') },
          { name: 'seq', wire: 'seq', source: 'json', codec: strict('ReceiptSeq', index) },
        ], cancellation: { parameter: 'signal' }, result: strict('OpenResult', result),
      }] };
    }
    // END generated descriptor
    const api = createInspectorApi(require('zod').z);
    const messages = {
      en: { saved: 'Saved memory', select: 'Choose a receipt', receipt: 'Receipt', loading: 'Reading saved revision…', unavailable: 'This saved revision is unavailable.', retry: 'Try again', back: 'Return to turn', memory: 'Memory', revision: 'Saved revision', current: 'Current revision', same: 'This is the current revision.', changed: 'A newer revision exists. The text below is the saved revision.', home: 'Home not assigned' },
      zh: { saved: '已保存的记忆', select: '选择回执', receipt: '回执', loading: '正在读取已保存的版本…', unavailable: '无法读取此版本。', retry: '重试', back: '返回此轮对话', memory: '记忆', revision: '已保存的版本', current: '当前版本', same: '此版本是当前版本。', changed: '已有更新的版本。以下是当时保存的文本。', home: '未分配归属空间' },
    };

    const inspectorStyles = `
.nxi-tail {
  appearance: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--dsw-font-family, ui-sans-serif, -apple-system, BlinkMacSystemFont, "SF Pro Text", sans-serif);
  font-size: 12.5px;
  font-weight: 500;
  color: var(--dsw-alias-label-secondary, #9B9589);
  background: color-mix(in srgb, #C99746 10%, transparent);
  border: 1px solid color-mix(in srgb, #C99746 38%, var(--dsw-alias-border-l2, #2C2924));
  border-radius: 5px;
  padding: 3px 9px;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}
.nxi-tail::before {
  content: "";
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #B88430;
  flex-shrink: 0;
}
.nxi-tail:hover {
  color: var(--dsw-alias-label-primary, #ECEAE3);
  background: color-mix(in srgb, #C99746 18%, transparent);
  border-color: #B88430;
}
.nxi-panel {
  --nxi-canvas: var(--dsw-alias-bg-base, #111110);
  --nxi-surface: var(--dsw-alias-bg-layer-1, #181715);
  --nxi-rule: var(--dsw-alias-border-l1, rgba(255, 255, 255, 0.09));
  --nxi-rule-strong: var(--dsw-alias-border-l2, rgba(255, 255, 255, 0.16));
  --nxi-ink: var(--dsw-alias-label-primary, #ECEAE3);
  --nxi-muted: var(--dsw-alias-label-secondary, #9B9589);
  --nxi-brass: #C99746;
  --nxi-brass-soft: rgba(201, 151, 70, 0.13);
  --nxi-ok: var(--dsw-static-green-500, #4DB6A4);
  --nxi-ok-soft: rgba(77, 182, 164, 0.12);
  --nxi-warn: var(--dsw-static-amber-500, #D69B46);
  --nxi-warn-soft: rgba(214, 155, 70, 0.13);
  --nxi-danger: var(--dsw-alias-label-error, #DC6B5A);
  --nxi-danger-soft: rgba(220, 107, 90, 0.13);
  --nxi-font-display: ui-serif, "New York", "Iowan Old Style", Georgia, serif;
  --nxi-font-sans: var(--dsw-font-family, ui-sans-serif, -apple-system, BlinkMacSystemFont, "SF Pro Text", sans-serif);
  --nxi-font-mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;

  box-sizing: border-box;
  height: 100%;
  overflow: auto;
  min-width: 0;
  background: var(--nxi-canvas);
  color: var(--nxi-ink);
  font-family: var(--nxi-font-sans);
  font-size: 13px;
  line-height: 1.45;
  overflow-wrap: anywhere;
  display: flex;
  flex-direction: column;
  -webkit-font-smoothing: antialiased;
}
.nxi-panel *, .nxi-panel *::before, .nxi-panel *::after { box-sizing: border-box; }
.nxi-head {
  padding: 10px 14px;
  background: var(--nxi-surface);
  border-bottom: 1px solid var(--nxi-rule);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.nxi-back {
  appearance: none;
  border: 0;
  border-bottom: 1px solid transparent;
  background: transparent;
  color: var(--nxi-brass);
  font: inherit;
  font-size: 12.5px;
  font-weight: 600;
  padding: 2px 0;
  cursor: pointer;
}
.nxi-back:hover { border-bottom-color: var(--nxi-brass); }
.nxi-select {
  max-width: 100%;
  font: inherit;
  font-size: 12px;
  color: var(--nxi-ink);
  background: var(--nxi-canvas);
  border: 1px solid var(--nxi-rule);
  border-radius: 5px;
  padding: 4px 8px;
}
.nxi-status-band {
  padding: 9px 14px;
  border-bottom: 1px solid var(--nxi-rule);
  border-left: 3px solid var(--nxi-ok);
  background: var(--nxi-ok-soft);
  font-family: var(--nxi-font-display);
  font-style: italic;
  font-weight: 600;
  font-size: 13px;
  color: var(--nxi-ok);
}
.nxi-status-band.is-warn {
  border-left-color: var(--nxi-warn);
  background: var(--nxi-warn-soft);
  color: var(--nxi-warn);
}
.nxi-status-band.is-danger {
  border-left-color: var(--nxi-danger);
  background: var(--nxi-danger-soft);
  color: var(--nxi-danger);
}
.nxi-prose-zone {
  padding: 14px 16px;
  background: var(--nxi-canvas);
  border-bottom: 1px solid var(--nxi-rule);
}
.nxi-prose {
  margin: 0;
  font-family: var(--nxi-font-sans);
  font-size: 13.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 40vh;
  overflow: auto;
  color: var(--nxi-ink);
}
.nxi-proof-band {
  padding: 12px 16px;
  background: var(--nxi-surface);
  border-bottom: 1px solid var(--nxi-rule);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.nxi-kv {
  margin: 0;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 5px 14px;
  font-size: 12px;
}
.nxi-kv dt {
  color: var(--nxi-muted);
  border-bottom: 1px solid var(--nxi-rule);
  padding-bottom: 4px;
}
.nxi-kv dd {
  margin: 0;
  font-family: var(--nxi-font-mono);
  font-variant-numeric: tabular-nums;
  border-bottom: 1px solid var(--nxi-rule);
  padding-bottom: 4px;
  overflow-wrap: anywhere;
}
.nxi-btn-brass {
  appearance: none;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  padding: 5px 11px;
  border-radius: 5px;
  border: 1px solid var(--nxi-brass);
  background: var(--nxi-brass-soft);
  color: var(--nxi-brass);
  cursor: pointer;
}
.nxi-btn-brass:hover {
  background: var(--nxi-brass);
  color: #FFFFFF;
}
.nxi-foot {
  font-size: 12px;
  color: var(--nxi-muted);
}
`;

    let tailCssInjected = false;
    function ensureTailCss() {
      if (tailCssInjected || typeof document === 'undefined' || !document.head) return;
      if (document.getElementById('nxi-tail-style')) { tailCssInjected = true; return; }
      const s = document.createElement('style');
      s.id = 'nxi-tail-style';
      s.textContent = inspectorStyles;
      document.head.appendChild(s);
      tailCssInjected = true;
    }

    const ident = value => typeof value === 'string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(value);
    // A tab occurrence and navigation revision identify one explicit open. DSH
    // can remount its body on collapse, docking, or session changes. Share the
    // pending/settled read for that occurrence only; never persist revision text.
    function Reader({ read, retry, t }) {
      const [reply, setReply] = useState(null);
      useEffect(() => {
        let active = true;
        read().then(result => { if (active) setReply(result); });
        return () => { active = false; };
      }, [read]);
      if (reply === null) {
        return h('div', { className: 'nxi-prose-zone' }, h('p', { role: 'status', style: { margin: 0, color: 'var(--nxi-muted)' } }, t('loading')));
      }
      if (!reply) {
        return h(
          'div',
          { className: 'nxi-status-band is-danger', style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, fontStyle: 'normal', fontFamily: 'var(--nxi-font-sans)' } },
          h('p', { role: 'status', style: { margin: 0 } }, t('unavailable')),
          h('button', { className: 'nxi-btn-brass', type: 'button', onClick: retry }, t('retry')),
        );
      }
      const isCurrent = reply.currentRevisionId === reply.savedRevisionId;
      const pair = (label, value) => h(React.Fragment, { key: label }, h('dt', null, t(label)), h('dd', null, value));
      return h(
        React.Fragment,
        null,
        h('p', { role: 'status', className: isCurrent ? 'nxi-status-band' : 'nxi-status-band is-warn', style: { margin: 0 } }, t(isCurrent ? 'same' : 'changed')),
        h('div', { className: 'nxi-prose-zone' }, h('pre', { className: 'nxi-prose', dir: 'auto', tabIndex: 0 }, reply.content)),
        h(
          'div',
          { className: 'nxi-proof-band' },
          h('dl', { className: 'nxi-kv' }, pair('memory', reply.memoryId), pair('revision', reply.savedRevisionId), !isCurrent && pair('current', reply.currentRevisionId)),
          h('small', { className: 'nxi-foot' }, t('home')),
        ),
      );
    }

    const cueId = (sessionId, turn) => `nexus-receipt-${sessionId}-${turn}`;
    function receiptSeqs(view, turn) {
      const rows = view?.turns?.[turn];
      return Array.isArray(rows) ? [...new Set(rows.map(r => r?.seq).filter(n => Number.isSafeInteger(n) && n >= 0))] : [];
    }

    function Tail({ turn, sessionId, useProjection, useAccess, openPanel, t }) {
      ensureTailCss();
      const seqs = receiptSeqs(useProjection('nexusInspectorReceipts'), turn.turn);
      const allowed = useAccess('nexusInspector/open');
      return allowed && seqs.length
        ? h(
            'button',
            {
              id: cueId(sessionId, turn.turn),
              className: 'nxi-tail',
              type: 'button',
              onClick: () => openPanel(turn.turn, seqs[0]),
            },
            t('saved'),
            seqs.length > 1 ? ` (${seqs.length})` : '',
          )
        : null;
    }

    function Panel({ sessionId, useTabInfo, useAccess, useProjection, getRead, t }) {
      const { tab } = useTabInfo();
      const { params, revision } = tab.navigation;
      const turn = params?.turn;
      const seq = params?.seq;
      const seqs = receiptSeqs(useProjection('nexusInspectorReceipts'), turn);
      const allowed = useAccess('nexusInspector/open');
      const origin = params?.sessionId === sessionId && Number.isSafeInteger(turn) && turn > 0;
      const back = useRef(null);
      const close = () => {
        tab.actions.close();
        if (origin) document.getElementById(cueId(sessionId, turn))?.focus();
      };
      useEffect(() => { if (tab.visible) back.current?.focus(); }, [tab.visible, revision]);
      const navigate = seq => tab.actions.openTab(kind, { params: { sessionId, turn, seq } });
      const ready = tab.visible && origin && allowed && seqs.includes(seq) && !tab.signal.aborted;
      return h(
        'section',
        {
          className: 'nxi-panel',
          'data-nexus-receipt-panel': '',
          'aria-label': t('saved'),
          onKeyDown: e => { if (e.key === 'Escape') { e.stopPropagation(); close(); } },
        },
        h('style', null, inspectorStyles),
        h(
          'div',
          { className: 'nxi-head' },
          h('button', { ref: back, className: 'nxi-back', type: 'button', onClick: close }, t('back')),
          ready && seqs.length > 1 && h(
            'select',
            {
              className: 'nxi-select',
              'aria-label': t('select'),
              value: seq,
              onChange: e => navigate(Number(e.target.value)),
            },
            seqs.map(n => h('option', { key: n, value: n }, `${t('receipt')} #${n}`)),
          ),
        ),
        ready
          ? h(Reader, { key: `${sessionId}:${tab.id}:${revision}:${seq}`, read: getRead(tab, turn, seq), retry: () => navigate(seq), t })
          : h('div', { className: 'nxi-status-band is-danger' }, h('p', { role: 'status', style: { margin: 0 } }, t('unavailable'))),
      );
    }

    return {
      inject: ['remote', 'slots', 'locale'],
      async apply(ctx) {
        const disposeApi = await ctx.remote.$mount(api);
        ctx.effect(() => disposeApi);
        ctx.effect(() => ctx.locale.register(ns, messages));
        await ctx.inject(['remote.nexusInspector', 'slots', 'sidebarRight', 'sidebarRightTabs'], ui => {
          const reads = new WeakMap();
          const t = ui.locale.bind(ns);
          ui.effect(() => ui.sidebarRightTabs.register({ id: panelId, kind, title: () => t('saved') }));
          ui.slots.inject(panelSlot, () => ui.slots.register({ name: panelSlot, key: panelId, locale: ns,
            inject: sessionId => ({ getRead(tab, turn, seq) {
              const revision = tab.navigation.revision;
              const cached = reads.get(tab.signal);
              if (cached?.revision === revision && cached.sessionId === sessionId && cached.seq === seq && cached.turn === turn) return cached.read;
              let promise;
              const read = () => promise ??= Promise.resolve()
                .then(() => !tab.signal.aborted && ui.remote.nexusInspector.open(sessionId, seq))
                .then(result => {
                  const r = result?.ok === true ? result.value : null;
                  return r?.status === 'ok' && r.seq === seq && r.turn === turn && ident(r.memoryId) && ident(r.savedRevisionId) && ident(r.currentRevisionId) && typeof r.content === 'string' ? r : false;
                }, () => false);
              reads.set(tab.signal, { sessionId, revision, seq, turn, read });
              return read;
            } }),
          }, Panel));
          ui.slots.inject(slot, () => ui.slots.register({ name: slot, id: panelId, order: 100, locale: ns,
            inject: sessionId => ({ openPanel(turn, seq) {
              if (ui.sidebarRight.mounted.getSnapshot() === sessionId) ui.sidebarRight.openTab(kind, { params: { sessionId, turn, seq } });
            } }),
          }, Tail));
        });
      },
    };
  },
});
