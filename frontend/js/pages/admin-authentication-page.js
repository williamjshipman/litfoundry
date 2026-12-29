/**
 * Admin Authentication page for LitFoundry (Task 4.3).
 * Manages Active Directory configuration, testing, enable/disable.
 * Admin-only access.
 */

import { h, ref } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';

import { apiClient } from '/frontend/js/api-client.js';

const failureReasons = {
  DirectoryConnectionError: 'could not connect',
  DirectoryBindError: 'service account was refused',
  DirectorySearchError: 'search failed',
};

export default {
  name: 'AdminAuthenticationPage',
  setup() {
    const adConfig = ref(null);
    const adEnabled = ref(false);
    const loading = ref(true);
    const testResults = ref(null);
    const testLoading = ref(false);
    const testError = ref('');
    const editMode = ref(false);
    const formData = ref({});
    const formError = ref('');
    const formLoading = ref(false);

    const fields = [
      ['domain_name', 'Domain name'], ['netbios_name', 'NetBIOS name'],
      ['upn_suffixes', 'UPN suffixes (comma-separated)'],
      ['domain_controllers', 'Domain controllers (comma-separated)'],
      ['base_dn', 'Base DN'], ['service_account_username', 'Service account username'],
      ['service_account_password', 'Service account password', 'password'],
      ['ca_bundle_pem', 'CA bundle PEM', 'textarea'],
      ['connection_timeout_seconds', 'Connection timeout (seconds)', 'number'],
      ['read_timeout_seconds', 'Read timeout (seconds)', 'number'],
      ['revalidation_interval_minutes', 'Revalidation interval (minutes)', 'number'],
      ['grace_period_minutes', 'Grace period (minutes)', 'number'],
    ];
    const beginEdit = () => {
      formData.value = {
        domain_name: '', netbios_name: '', upn_suffixes: [],
        domain_controllers: [], base_dn: '', tls_mode: 'ldaps',
        connection_timeout_seconds: 5, read_timeout_seconds: 10,
        revalidation_interval_minutes: 15, grace_period_minutes: 60,
        service_account_username: '', ...adConfig.value,
        service_account_password: '', ca_bundle_pem: '',
      };
      for (const key of ['upn_suffixes', 'domain_controllers']) {
        formData.value[key] = (formData.value[key] || []).join(', ');
      }
      formError.value = '';
      editMode.value = true;
    };
    const loadAdConfig = async () => {
      loading.value = true;
      try {
        adConfig.value = await apiClient.get('/admin/ad-directory');
        adEnabled.value = adConfig.value?.enabled || false;
      } catch (err) {
        formError.value = err.message || 'Failed to load AD configuration';
      } finally {
        loading.value = false;
      }
    };
    const handleTestConnection = async () => {
      testLoading.value = true;
      testError.value = '';
      testResults.value = null;
      try {
        // A failed test answers 400 and still describes every controller.
        const result = await apiClient.post('/admin/ad-directory/test', {}, {
          validateStatus: status => status === 200 || status === 400,
        });
        if (result.checks) testResults.value = result;
        else testError.value = result.message || 'Connection test failed';
        // A failed test turns Active Directory off, so show the current state.
        await loadAdConfig();
      } catch (err) {
        testError.value = err.message || 'Connection test failed';
      } finally {
        testLoading.value = false;
      }
    };
    const handleSaveConfig = async () => {
      formLoading.value = true;
      formError.value = '';
      try {
        const payload = {};
        for (const [key, , type] of fields) {
          const value = formData.value[key];
          if (key === 'service_account_password' || key === 'ca_bundle_pem') {
            if (!value) continue;
          }
          payload[key] = type === 'number' ? Number(value) : value;
        }
        for (const key of ['upn_suffixes', 'domain_controllers']) {
          payload[key] = payload[key].split(',').map(item => item.trim()).filter(Boolean);
        }
        payload.tls_mode = formData.value.tls_mode;
        await apiClient.put('/admin/ad-directory', payload);
        formData.value.service_account_password = '';
        formData.value.ca_bundle_pem = '';
        testResults.value = null;
        editMode.value = false;
        await loadAdConfig();
      } catch (err) {
        formError.value = err.message || 'Failed to save AD configuration';
      } finally {
        formLoading.value = false;
      }
    };
    const handleToggleEnabled = async () => {
      if (adEnabled.value && !confirm('Disable Active Directory sign-in?')) return;
      formLoading.value = true;
      formError.value = '';
      try {
        await apiClient.put('/admin/ad-directory', { enabled: !adEnabled.value });
        await loadAdConfig();
      } catch (err) {
        formError.value = err.message || 'Failed to toggle AD';
      } finally {
        formLoading.value = false;
      }
    };
    const handleDeleteConfig = async () => {
      if (!confirm('Are you sure you want to remove the Active Directory configuration?')) return;
      formLoading.value = true;
      formError.value = '';
      try {
        await apiClient.delete('/admin/ad-directory');
        testResults.value = null;
        await loadAdConfig();
      } catch (err) {
        formError.value = err.message || 'Failed to delete configuration';
      } finally {
        formLoading.value = false;
      }
    };

    loadAdConfig();

    return () =>
      h('div', { class: 'p-6 max-w-4xl mx-auto' }, [
        h('h1', { class: 'text-3xl font-bold mb-6' }, 'Authentication'),

        loading.value && h('p', { class: 'text-gray-600' }, 'Loading...'),

        !loading.value && h('div', { class: 'grid gap-6' }, [
          // Status section
          h('div', { class: 'bg-white p-6 rounded-lg shadow' }, [
            h('h2', { class: 'text-2xl font-bold mb-4' }, 'Active Directory Status'),
            h('div', { class: 'space-y-4' }, [
              h('div', { class: 'flex items-center justify-between' }, [
                h('span', { class: 'font-semibold' }, 'Status'),
                h('span', {
                  class: adEnabled.value
                    ? 'px-3 py-1 bg-green-100 text-green-800 rounded-full text-sm font-semibold'
                    : 'px-3 py-1 bg-gray-100 text-gray-800 rounded-full text-sm font-semibold',
                },
                adEnabled.value ? 'Enabled' : 'Disabled'
                ),
              ]),
              adConfig.value && h('div', { class: 'text-sm text-gray-600' }, [
                h('p', `Domain: ${adConfig.value.domain_name}`),
                h('p', `Controllers: ${adConfig.value.domain_controllers?.join(', ') || 'Not configured'}`),
              ]),
            ]),
          ]),

          formError.value && h('div', { role: 'alert', class: 'text-red-700' }, formError.value),
          !adConfig.value && !editMode.value && h('button', { onClick: beginEdit }, 'Configure Active Directory'),
          editMode.value && h('form', {
            class: 'grid gap-3 bg-white rounded p-6',
            onSubmit: event => { event.preventDefault(); handleSaveConfig(); },
          }, [
            ...fields.map(([key, label, type]) => h('label', { class: 'block' }, [
              h('span', label),
              h(type === 'textarea' ? 'textarea' : 'input', {
                type: type || 'text',
                class: 'block w-full border rounded px-3 py-2',
                value: formData.value[key],
                onInput: event => { formData.value[key] = event.target.value; },
              }),
            ])),
            h('label', ['TLS mode', h('select', {
              value: formData.value.tls_mode,
              onChange: event => { formData.value.tls_mode = event.target.value; },
            }, [h('option', { value: 'ldaps' }, 'LDAPS'), h('option', { value: 'starttls' }, 'StartTLS')])]),
            h('button', { type: 'submit', disabled: formLoading.value }, 'Save Configuration'),
            h('button', { type: 'button', onClick: () => { formData.value = {}; editMode.value = false; } }, 'Cancel'),
          ]),

          // Configuration section
          adConfig.value && !editMode.value && h('div', { class: 'bg-white p-6 rounded-lg shadow' }, [
            h('h2', { class: 'text-2xl font-bold mb-4' }, 'Configuration'),
            h('dl', { class: 'grid grid-cols-2 gap-4 text-sm mb-6' }, [
              [h('dt', { class: 'font-semibold text-gray-700' }, 'Domain'), h('dd', { class: 'text-gray-900' }, adConfig.value.domain_name || '—')],
              [h('dt', { class: 'font-semibold text-gray-700' }, 'NetBIOS Name'), h('dd', { class: 'text-gray-900' }, adConfig.value.netbios_name || '—')],
              [h('dt', { class: 'font-semibold text-gray-700' }, 'Base DN'), h('dd', { class: 'text-gray-900' }, adConfig.value.base_dn || '—')],
              [h('dt', { class: 'font-semibold text-gray-700' }, 'TLS Mode'), h('dd', { class: 'text-gray-900' }, adConfig.value.tls_mode || '—')],
              [h('dt', { class: 'font-semibold text-gray-700' }, 'Revalidation Interval'), h('dd', { class: 'text-gray-900' }, `${adConfig.value.revalidation_interval_minutes || 15} minutes`)],
              [h('dt', { class: 'font-semibold text-gray-700' }, 'Grace Period'), h('dd', { class: 'text-gray-900' }, `${adConfig.value.grace_period_minutes || 60} minutes`)],
            ]),
            h('div', { class: 'space-x-2' }, [
              h('button', {
                onClick: beginEdit,
                class: 'px-4 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700',
              }, 'Edit'),
              h('button', {
                onClick: handleTestConnection,
                disabled: testLoading.value,
                class: 'px-4 py-2 bg-green-600 text-white rounded-md hover:bg-green-700 disabled:bg-gray-400',
              }, testLoading.value ? 'Testing...' : 'Test Connection'),
              h('button', {
                onClick: handleToggleEnabled,
                disabled: formLoading.value,
                class: adEnabled.value
                  ? 'px-4 py-2 bg-red-600 text-white rounded-md hover:bg-red-700 disabled:bg-gray-400'
                  : 'px-4 py-2 bg-green-600 text-white rounded-md hover:bg-green-700 disabled:bg-gray-400',
              }, adEnabled.value ? 'Disable AD' : 'Enable AD'),
              h('button', {
                onClick: handleDeleteConfig,
                disabled: formLoading.value,
                class: 'px-4 py-2 bg-gray-600 text-white rounded-md hover:bg-gray-700 disabled:bg-gray-400',
              }, 'Remove Configuration'),
            ]),
          ]),

          // Test results
          testResults.value && h('div', { class: 'bg-blue-50 p-6 rounded-lg border border-blue-200' }, [
            h('h3', { class: 'text-lg font-bold mb-4 text-blue-900' }, 'Connection Test Results'),
            h('p', testResults.value.message || (testResults.value.success ? 'Connection successful' : 'Connection failed')),
            h('div', { class: 'space-y-2 text-sm' }, [
              testResults.value.checks && h('div', { class: 'space-y-1' }, [
                h('strong', 'Domain Controllers:'),
                testResults.value.checks.map(ctrl =>
                  h('p', { key: ctrl.controller, class: 'ml-4' }, ctrl.controller + ': ' +
                    (ctrl.success ? 'Passed' : failureReasons[ctrl.error] || 'Failed'))
                ),
              ]),
            ]),
          ]),

          testError.value && h('div', { class: 'bg-red-50 p-4 rounded-lg border border-red-200 text-red-800' }, testError.value),

          // Guidance section
          h('div', { class: 'bg-yellow-50 p-6 rounded-lg border border-yellow-200' }, [
            h('h3', { class: 'text-lg font-bold text-yellow-900 mb-2' }, 'Lockout Threshold Guidance'),
            h('p', { class: 'text-sm text-yellow-800 mb-2' },
              'The AD throttling limit (default 3 failures per identifier per 15 minutes) must stay below ' +
              'your domain\'s lockout threshold to prevent denial-of-service via failed sign-in attempts.'
            ),
            h('p', { class: 'text-sm text-yellow-800' },
              'Common domain defaults: 5 failed attempts within 30 minutes causes lockout. ' +
              'Adjust the throttling limit if your domain uses a stricter threshold.'
            ),
          ]),
        ]),
      ]);
  },
};
