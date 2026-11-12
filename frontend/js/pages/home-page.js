/**
 * Home page for LitFoundry.
 * Shows the user's owned, shared, and visible projects.
 * Provides filters and a create button.
 */

import { h, ref, onMounted } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';
import { LoadingComponent, EmptyComponent, ErrorComponent } from '../components.js';

export default {
  name: 'HomePage',
  setup() {
    const projects = ref([]);
    const loading = ref(true);
    const error = ref(null);
    const filterState = ref('all'); // all, active, archived
    const filterText = ref('');

    /**
     * Load projects from API
     */
    const loadProjects = async () => {
      loading.value = true;
      error.value = null;
      try {
        const response = await fetch('/api/v1/projects', {
          credentials: 'include',
        });

        if (!response.ok) {
          const data = await response.json();
          throw new Error(data.message || 'Failed to load projects');
        }

        const data = await response.json();
        projects.value = data.items || [];
      } catch (err) {
        error.value = err.message;
        console.error('Failed to load projects:', err);
      } finally {
        loading.value = false;
      }
    };

    /**
     * Retry loading projects
     */
    const retryLoad = () => {
      loadProjects();
    };

    /**
     * Navigate to project
     */
    const openProject = (projectId) => {
      window.history.pushState(null, '', `/projects/${projectId}`);
      window.dispatchEvent(new PopStateEvent('popstate'));
    };

    /**
     * Navigate to create project
     */
    const createProject = () => {
      window.history.pushState(null, '', '/projects/new');
      window.dispatchEvent(new PopStateEvent('popstate'));
    };

    /**
     * Filter projects based on state and text
     */
    const filteredProjects = () => {
      return projects.value.filter(p => {
        // Filter by state
        if (filterState.value === 'active' && p.state === 'archived') return false;
        if (filterState.value === 'archived' && p.state !== 'archived') return false;

        // Filter by text
        if (filterText.value) {
          const query = filterText.value.toLowerCase();
          return (
            p.title.toLowerCase().includes(query) ||
            (p.description && p.description.toLowerCase().includes(query))
          );
        }

        return true;
      });
    };

    /**
     * Group projects by ownership
     */
    const groupedProjects = () => {
      const filtered = filteredProjects();
      const owned = [];
      const shared = [];
      const visible = [];

      for (const project of filtered) {
        if (project.is_owned) {
          owned.push(project);
        } else if (project.is_shared) {
          shared.push(project);
        } else {
          visible.push(project);
        }
      }

      return { owned, shared, visible };
    };

    /**
     * Render a project card
     */
    const renderProjectCard = (project) => {
      return h('div', {
        class: 'project-card border border-gray-300 rounded-lg p-4 hover:shadow-lg cursor-pointer',
        onClick: () => openProject(project.id),
      }, [
        h('div', { class: 'flex justify-between items-start' }, [
          h('div', { class: 'flex-1' }, [
            h('h3', { class: 'text-lg font-semibold text-gray-900' }, project.title),
            project.description && h('p', { class: 'text-sm text-gray-600 mt-1' }, project.description),
          ]),
          project.state === 'archived' && h('span', {
            class: 'px-2 py-1 text-xs font-medium bg-gray-200 text-gray-700 rounded',
          }, 'Archived'),
        ]),
        h('div', { class: 'flex justify-between items-center mt-4 text-xs text-gray-500' }, [
          h('span', `Owner: ${project.owner_name || 'Unknown'}`),
          h('span', new Date(project.updated_at || project.created_at).toLocaleDateString()),
        ]),
      ]);
    };

    /**
     * Render a project group
     */
    const renderProjectGroup = (groupTitle, groupProjects) => {
      if (groupProjects.length === 0) return null;

      return h('div', { class: 'mb-8' }, [
        h('h2', { class: 'text-xl font-semibold text-gray-900 mb-4' }, groupTitle),
        h('div', {
          class: 'grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4',
        }, groupProjects.map(p => renderProjectCard(p))),
      ]);
    };

    /**
     * Render loading state
     */
    const renderLoading = () => {
      return LoadingComponent({ message: 'Loading projects...' });
    };

    /**
     * Render error state
     */
    const renderError = () => {
      return ErrorComponent({
        title: 'Failed to load projects',
        message: error.value,
        onRetry: retryLoad,
      });
    };

    /**
     * Render empty state
     */
    const renderEmpty = () => {
      return EmptyComponent({
        title: 'No projects found',
        message: 'Create your first project to get started',
      });
    };

    /**
     * Render projects
     */
    const renderProjects = () => {
      const grouped = groupedProjects();
      const hasProjects = grouped.owned.length > 0 || grouped.shared.length > 0 || grouped.visible.length > 0;

      if (!hasProjects) {
        return renderEmpty();
      }

      return h('div', [
        grouped.owned.length > 0 && renderProjectGroup('My Projects', grouped.owned),
        grouped.shared.length > 0 && renderProjectGroup('Shared with Me', grouped.shared),
        grouped.visible.length > 0 && renderProjectGroup('Other Projects', grouped.visible),
      ]);
    };

    /**
     * Main render function
     */
    const render = () => {
      return h('div', { class: 'home-page' }, [
        // Header with title and create button
        h('div', { class: 'flex justify-between items-center mb-8' }, [
          h('h1', { class: 'text-3xl font-bold text-gray-900' }, 'Projects'),
          h('button', {
            class: 'px-4 py-2 bg-blue-600 text-white rounded hover:bg-blue-700',
            onClick: createProject,
          }, 'New Project'),
        ]),

        // Filters
        h('div', { class: 'flex gap-4 mb-6' }, [
          h('div', { class: 'flex-1' }, [
            h('input', {
              type: 'text',
              placeholder: 'Search projects...',
              value: filterText.value,
              onInput: (e) => { filterText.value = e.target.value; },
              class: 'w-full px-4 py-2 border border-gray-300 rounded',
            }),
          ]),
          h('div', { class: 'flex gap-2' }, [
            ['all', 'Active', 'archived'].map(state => {
              const label = state === 'all' ? 'All' : state === 'active' ? 'Active' : 'Archived';
              return h('button', {
                class: `px-4 py-2 rounded ${
                  filterState.value === state
                    ? 'bg-blue-600 text-white'
                    : 'bg-gray-200 text-gray-700 hover:bg-gray-300'
                }`,
                onClick: () => { filterState.value = state; },
              }, label);
            }),
          ]),
        ]),

        // Content
        loading.value
          ? renderLoading()
          : error.value
          ? renderError()
          : renderProjects(),
      ]);
    };

    // Load projects on mount
    onMounted(() => {
      loadProjects();
    });

    return render;
  },
};
