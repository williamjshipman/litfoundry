/**
 * LitFoundry SPA main entry point.
 * 
 * Initializes Vue runtime, router, API client, and mounts the app.
 */

import { createApp, h, ref, onMounted, defineComponent } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';
import { apiClient } from '/frontend/js/api-client.js';
import HomePage from '/frontend/js/pages/home-page.js';
import SignInPage from '/frontend/js/pages/sign-in-page.js';
import PasswordChangePage from '/frontend/js/pages/password-change-page.js';
import NewProjectPage from '/frontend/js/pages/new-project-page.js';
import SetupPage from '/frontend/js/pages/setup-page.js';
import AdminAuthenticationPage from '/frontend/js/pages/admin-authentication-page.js';
import AdminUsersPage from '/frontend/js/pages/admin-users-page.js';
import AdminAuditPage from '/frontend/js/pages/admin-audit-page.js';
import AdminLogsPage from '/frontend/js/pages/admin-logs-page.js';
import AdminSystemPage from '/frontend/js/pages/admin-system-page.js';
import AboutPage from '/frontend/js/pages/about-page.js';
import { ProjectWorkspacePage } from '/frontend/js/pages/project-workspace-page.js';

/**
 * Router component that handles client-side routing
 */
const adminRoutes = {
  '/admin': AdminUsersPage,
  '/admin/users': AdminUsersPage,
  '/admin/authentication': AdminAuthenticationPage,
  '/admin/audit': AdminAuditPage,
  '/admin/logs': AdminLogsPage,
  '/admin/system': AdminSystemPage,
};

const NotFoundPage = () => h('section', [
  h('h1', { class: 'text-2xl font-bold' }, 'Page Not Found'),
  h('a', { href: '/', class: 'text-blue-600 underline' }, 'Back to Home'),
]);

const RouterComponent = defineComponent({
  name: 'RouterView',
  setup() {
    const currentRoute = ref(null);
    const currentComponent = ref(null);
    const routeParams = ref({});

    // Update the current component based on the route
    const updateRoute = async () => {
      const path = window.location.pathname;

      // Find the matching route
      let component = null;
      let params = {};
      
      if (path === '/') {
        component = HomePage;
      } else if (path === '/setup') {
        component = SetupPage;
      } else if (Object.hasOwn(adminRoutes, path)) {
        component = adminRoutes[path];
      } else if (path === '/about') {
        component = AboutPage;
      } else if (path === '/sign-in') {
        component = SignInPage;
      } else if (path === '/password-change') {
        component = PasswordChangePage;
      } else if (path === '/projects/new') {
        component = NewProjectPage;
      } else if (path.startsWith('/projects/')) {
        // Extract project ID from /projects/{id}
        const matches = path.match(/^\/projects\/([^/]+)\/?$/);
        if (matches && matches[1]) {
          component = ProjectWorkspacePage;
          params = { projectId: matches[1], apiClient };
        }
      }
      
      // Render an explicit not-found screen for unknown routes
      if (!component) {
        component = NotFoundPage;
      }
      
      currentRoute.value = path;
      currentComponent.value = component;
      routeParams.value = params;
    };
    
    // Listen for navigation events
    const handlePopState = () => {
      updateRoute();
    };
    
    onMounted(() => {
      window.addEventListener('popstate', handlePopState);
      updateRoute();
    });
    
    return () => {
      const Component = currentComponent.value;
      if (!Component) {
        return h('div', { class: 'p-4' }, 'Loading...');
      }
      
      // Check if it's a Vue component with setup
      if (Component.setup) {
        return h(Component, { ...routeParams.value, key: currentRoute.value });
      }
      
      // Otherwise it's a function component
      return Component(routeParams.value);
    };
  },
});

/**
 * Root component - the SPA shell
 */
const AppShell = defineComponent({
  setup() {
    const signedIn = ref(false);
    const isAdmin = ref(false);
    const signOutError = ref('');
    const signingOut = ref(false);

    const loadAccount = () => apiClient.get('/auth/me', { _skipAuthRefresh: true });

    const signOut = async () => {
      signingOut.value = true;
      signOutError.value = '';
      try {
        await apiClient.post('/auth/logout');
        window.location.href = '/sign-in';
      } catch (err) {
        // Without an answer the session may still be open, so do not pretend otherwise.
        signOutError.value = 'Sign-out failed: ' + err.message;
        signingOut.value = false;
      }
    };

    onMounted(async () => {
      if (!apiClient.getCSRFToken() && !apiClient.getCSRFToken(true)) return;
      try {
        const account = await loadAccount().catch(async (err) => {
          if (err.status !== 401 || !apiClient.getCSRFToken(true)) throw err;
          await apiClient.refreshSession();
          return loadAccount();
        });
        signedIn.value = true;
        isAdmin.value = account.role === 'admin' || account.user?.role === 'admin';
      } catch {
        // Individual protected screens handle authentication errors.
      }
    });
    return () => renderShell({
      signedIn: signedIn.value,
      isAdmin: isAdmin.value,
      signingOut: signingOut.value,
      signOutError: signOutError.value,
      signOut,
    });
  },
});

function renderShell({ signedIn, isAdmin, signingOut, signOutError, signOut }) {
  return h('div', { class: 'app-container' }, [
    h('header', { class: 'navbar border-b border-gray-200 shadow' }, [
      h('div', { class: 'max-w-7xl mx-auto px-4 py-4' }, [
        h('h1', { class: 'text-2xl font-bold text-gray-900' }, 'LitFoundry'),
        h('p', { class: 'text-sm text-gray-600' }, document.getElementById('app')?.dataset.productTagline),
        h('nav', { 'aria-label': 'Application', class: 'flex gap-3 flex-wrap' }, [
          h('a', { href: '/', class: 'text-blue-600' }, 'Home'),
          ...(isAdmin ? [
            h('a', { href: '/admin/users', class: 'text-blue-600' }, 'Users'),
            h('a', { href: '/admin/authentication', class: 'text-blue-600' }, 'Authentication'),
            h('a', { href: '/admin/audit', class: 'text-blue-600' }, 'Audit'),
            h('a', { href: '/admin/logs', class: 'text-blue-600' }, 'Logs'),
            h('a', { href: '/admin/system', class: 'text-blue-600' }, 'System'),
          ] : []),
          h('a', { href: '/about', class: 'router-link text-blue-600',
            onClick: (event) => {
              if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              window.history.pushState(null, '', '/about');
              window.dispatchEvent(new PopStateEvent('popstate'));
            },
          }, 'About'),
          signedIn && h('button', {
            type: 'button', class: 'text-blue-600', disabled: signingOut, onClick: signOut,
          }, 'Sign out'),
        ]),
        signOutError && h('p', { role: 'alert', class: 'text-red-700' }, signOutError),
      ]),
    ]),
    h('main', { class: 'main-content max-w-7xl mx-auto px-4 py-6' }, [
      h(RouterComponent),
    ]),
  ]);
}

/**
 * Initialize and mount the application
 */
async function main() {
  // Create Vue app
  const app = createApp({
    setup() {
      return () => h(AppShell);
    },
  });

  // Make API client available globally
  app.config.globalProperties.$api = apiClient;

  // Mount to DOM
  const container = document.getElementById('app');
  if (!container) {
    console.error('App container (#app) not found');
    return;
  }

  const instance = app.mount(container);
}

// Start the app when DOM is ready
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', main);
} else {
  main().catch(err => {
    console.error('Failed to initialize app:', err);
  });
}
