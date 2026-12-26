/**
 * LitFoundry SPA main entry point.
 * 
 * Initializes Vue runtime, router, API client, and mounts the app.
 */

import { createApp, h, ref, onMounted, defineComponent } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';
import { Router } from '/frontend/js/router.js';
import { apiClient } from '/frontend/js/api-client.js';
import HomePage from '/frontend/js/pages/home-page.js';
import SignInPage from '/frontend/js/pages/sign-in-page.js';
import PasswordChangePage from '/frontend/js/pages/password-change-page.js';
import NewProjectPage from '/frontend/js/pages/new-project-page.js';
import AboutPage from '/frontend/js/pages/about-page.js';
import { ProjectWorkspacePage } from '/frontend/js/pages/project-workspace-page.js';

/**
 * Router component that handles client-side routing
 */
const RouterComponent = defineComponent({
  name: 'RouterView',
  setup() {
    const currentRoute = ref(null);
    const currentComponent = ref(null);
    const routeParams = ref({});
    const router = new Router();
    
    // Update the current component based on the route
    const updateRoute = async () => {
      const path = window.location.pathname;
      
      // Find the matching route
      let component = null;
      let params = {};
      
      if (path === '/') {
        component = HomePage;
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
      
      // Default to home page for unknown routes
      if (!component) {
        component = HomePage;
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
function AppShell() {
  return h('div', { class: 'app-container' }, [
    h('header', { class: 'navbar border-b border-gray-200 shadow' }, [
      h('div', { class: 'max-w-7xl mx-auto px-4 py-4' }, [
        h('h1', { class: 'text-2xl font-bold text-gray-900' }, 'LitFoundry'),
        h('p', { class: 'text-sm text-gray-600' }, document.getElementById('app')?.dataset.productTagline),
        h('nav', { 'aria-label': 'Application' }, [
          h('a', { href: '/about', class: 'router-link text-blue-600',
            onClick: (event) => {
              if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              window.history.pushState(null, '', '/about');
              window.dispatchEvent(new PopStateEvent('popstate'));
            },
          }, 'About'),
        ]),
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
