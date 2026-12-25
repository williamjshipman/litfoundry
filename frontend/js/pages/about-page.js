/**
 * About page: render public product metadata supplied by the server.
 */

import { h } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';

export default {
  name: 'AboutPage',
  setup() {
    const metadata = document.getElementById('app')?.dataset ?? {};
    return () =>
      h('div', { class: 'min-h-screen bg-gray-50 py-12 px-4' }, [
        h('div', { class: 'max-w-2xl mx-auto' }, [
          h('div', { class: 'bg-white p-8 rounded-lg shadow' }, [
            h('h1', { class: 'text-4xl font-bold text-gray-900 mb-2' }, metadata.productName),
            h('p', { class: 'text-xl text-gray-600 mb-8' }, metadata.productTagline),
            h('section', { class: 'mb-8' }, [
              h('h2', { class: 'text-2xl font-bold mb-4' }, 'About'),
              h('p', { class: 'text-gray-700 mb-4' }, metadata.productDescription),
            ]),
            h('section', { class: 'mb-8' }, [
              h('h2', { class: 'text-2xl font-bold mb-4' }, 'Information'),
              h('dl', { class: 'space-y-3' }, [
                h('dt', { class: 'font-semibold' }, 'Version'),
                h('dd', { class: 'text-gray-600', id: 'about-version' }, metadata.productVersion),
                h('dt', { class: 'font-semibold' }, 'License'),
                h('dd', { class: 'text-gray-600' }, metadata.productLicense),
              ]),
            ]),
            h('section', { class: 'bg-yellow-50 border-l-4 border-yellow-400 p-4 rounded' }, [
              h('h2', { class: 'text-xl font-bold mb-2 text-yellow-900' }, 'Administrator Disclosure'),
              h('p', { class: 'text-yellow-800' }, metadata.productAdminDisclosure),
            ]),
          ]),
        ]),
      ]);
  },
};
