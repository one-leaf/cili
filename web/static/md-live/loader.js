// Modified by OneLeaf for Cili Agent on 2026-12-30: load locally vendored
// highlight.js / KaTeX instead of CDN (dropped integrity attributes).
// Originated from Online-Markdown-Editor (Apache-2.0):
// https://github.com/AntlerPotato/Online-Markdown-Editor
//
// Loads highlight.js and KaTeX the first time a document needs them, so a
// document without code or formulas never downloads either. Listeners are
// told when one arrives, to render again with it.
(function (MDE) {
    // Each file with its hash (integrity): the browser refuses any other
    // content. ready() looks for the library's function, not just the name:
    // an element with id="katex" in the document is window.katex too.
    // 本地 vendored 资源（cili 离线可用，不依赖 CDN）
    const LIBS = {
        hljs: {
            styles: [],
            scripts: [['/static/libs/highlight.min.js']],
            ready: () => !!window.hljs && typeof window.hljs.highlight === 'function'
        },
        katex: {
            styles: [['/static/libs/katex/katex.min.css']],
            scripts: [['/static/libs/katex/katex.min.js']],
            ready: () => !!window.katex && typeof window.katex.renderToString === 'function'
        }
    };
    const RETRY_AFTER = 30000; // ms before a failed library may be requested again

    const loading = Object.create(null);
    const listeners = [];

    function addTag(tag, attributes) {
        return new Promise((resolve, reject) => {
            const el = document.createElement(tag);
            Object.assign(el, attributes);
            el.onload = () => resolve();
            el.onerror = () => {
                el.remove();
                reject(new Error(`Could not load ${attributes.src || attributes.href}`));
            };
            document.head.appendChild(el);
        });
    }

    function load(name) {
        const lib = LIBS[name];
        if (lib.ready()) return Promise.resolve();
        if (!loading[name]) {
            loading[name] = Promise.all([
                ...lib.styles.map(([href]) => addTag('link', { rel: 'stylesheet', href })),
                ...lib.scripts.map(([src]) => addTag('script', { src, async: true }))
            ]).then(() => {
                listeners.forEach((fn) => fn(name));
            }, (err) => {
                // Offline or blocked: keep showing plain code / TeX, try again later
                console.warn(err.message);
                setTimeout(() => { delete loading[name]; }, RETRY_AFTER);
                throw err;
            });
        }
        return loading[name];
    }

    MDE.loader = {
        load,
        ready: (name) => LIBS[name].ready(),
        // Fire and forget: renderers ask for a library and carry on without it
        request(name) {
            load(name).catch(() => { /* already reported */ });
        },
        onLoad(fn) {
            listeners.push(fn);
        }
    };
})(window.MDE = window.MDE || {});
