/**
 * Admin System page for LitFoundry (Task 6.3).
 * Shows system information, run mode, proxy configuration, and readiness checks.
 * Admin-only access.
 */

import { h, ref } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';

import { apiClient } from '/frontend/js/api-client.js';

export default {
  name: 'AdminSystemPage',
  setup() {
    const systemInfo = ref(null);
    const readinessChecks = ref(null);
    const loading = ref(true);
    const error = ref('');

    const loadSystemInfo = async () => {
      loading.value = true;
      try {
        error.value = '';
        // Readiness 503 for authorized administrators includes real diagnostics.
        readinessChecks.value = await apiClient.get('/health/ready', {
          validateStatus: status => status === 200 || status === 503,
        });
        systemInfo.value = readinessChecks.value.system || null;
        if (!systemInfo.value) error.value = readinessChecks.value.reason || 'Diagnostics unavailable';
      } catch (err) {
        error.value = err.message || 'Failed to load system info';
      } finally {
        loading.value = false;
      }
    };

    loadSystemInfo();

    return () =>
      h('div', { class: 'p-6 max-w-4xl mx-auto' }, [
        h('h1', { class: 'text-3xl font-bold mb-6' }, 'System Information'),

        loading.value && h('p', 'Loading diagnostics...'),
        error.value && h('p', { role: 'alert' }, error.value),
        systemInfo.value &&
          h('div', { class: 'grid gap-6' }, [
            h('div', { class: 'bg-white p-6 rounded-lg shadow' }, [
              h('h2', { class: 'text-2xl font-bold mb-4' }, 'Versions'),
              h('dl', { class: 'grid grid-cols-2 gap-4' }, [
                [h('dt', { class: 'font-semibold' }, 'LitFoundry'), h('dd', { class: 'text-gray-600' }, systemInfo.value.version)],
                [h('dt', { class: 'font-semibold' }, 'Python'), h('dd', { class: 'text-gray-600' }, systemInfo.value.pythonVersion)],
                [h('dt', { class: 'font-semibold' }, 'Framework'), h('dd', { class: 'text-gray-600' }, systemInfo.value.framework)],
                [h('dt', { class: 'font-semibold' }, 'Database'), h('dd', { class: 'text-gray-600' }, systemInfo.value.database)],
              ]),
            ]),

            h('div', { class: 'bg-white p-6 rounded-lg shadow' }, [
              h('h2', { class: 'text-2xl font-bold mb-4' }, 'Configuration'),
              h('dl', { class: 'grid grid-cols-2 gap-4' }, [
                [h('dt', { class: 'font-semibold' }, 'Run Mode'), h('dd', { class: 'text-gray-600' }, systemInfo.value.runMode)],
                [h('dt', { class: 'font-semibold' }, 'Hostname'), h('dd', { class: 'text-gray-600 break-all' }, systemInfo.value.hostname)],
                [h('dt', { class: 'font-semibold' }, 'Environment'), h('dd', { class: 'text-gray-600' }, systemInfo.value.environment)],
                [h('dt', { class: 'font-semibold' }, 'Trusted Proxies'), h('dd', {}, systemInfo.value.trustedProxies.join(', ') || 'None')],
                [h('dt', { class: 'font-semibold' }, 'Allowed Hosts'), h('dd', {}, systemInfo.value.allowedHosts.join(', ') || 'Not configured')],
                [h('dt', { class: 'font-semibold' }, 'Port'), h('dd', {}, systemInfo.value.port ?? 'Not configured')],
              ]),
            ]),

            h('div', { class: 'bg-white p-6 rounded-lg shadow' }, [
              h('h2', { class: 'text-2xl font-bold mb-4' }, 'Schema and Migration Status'),
              h('dl', { class: 'space-y-2' }, [
                ...Object.entries(readinessChecks.value.migrations || {}).map(([key, value]) => [
                  h('dt', { class: 'font-semibold' }, key),
                  h('dd', {}, value == null ? 'No migration recorded' : typeof value === 'object' ? JSON.stringify(value) : String(value)),
                ]),
              ]),
            ]),

            readinessChecks.value &&
              h('div', { class: 'bg-white p-6 rounded-lg shadow' }, [
                h('h2', { class: 'text-2xl font-bold mb-4' }, 'Readiness Checks'),
                h('dl', { class: 'space-y-2' }, [
                  [
                    h('dt', { class: 'font-semibold' }, 'Status'),
                    h('dd', {
                      class: readinessChecks.value.status === 'ready' 
                        ? 'text-green-600 font-semibold' 
                        : 'text-red-600 font-semibold'
                    }, readinessChecks.value.status),
                  ],
                  ...(readinessChecks.value.checks
                    ? Object.entries(readinessChecks.value.checkDetails || {}).map(([key, value]) => [
                        h('dt', { class: 'font-semibold text-sm' }, key),
                        h('dd', {
                          class: value.status === 'ok' ? 'text-green-600 text-sm' : 'text-red-600 text-sm'
                        }, [value.status, value.reason, value.free_mb && value.free_mb + ' MB free'].filter(Boolean).join(' - ')),
                      ])
                    : []),
                ]),
              ]),
          ]),
      ]);
  },
};
