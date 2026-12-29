/**
 * Home page for LitFoundry.
 * Shows the user's owned, shared, and visible projects.
 * Provides filters and a create button.
 */

import { h, ref, onMounted, onUnmounted } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';
import { LoadingComponent, EmptyComponent, ErrorComponent } from '../components.js';
import { apiClient } from '../api-client.js';

// Keep job-list polling separate from project loading so a temporary job API
// failure does not replace the discoverable projects on Home.
const RecentJobs = {
  name: 'RecentJobs',
  setup() {
    const jobs = ref([]);
    const loading = ref(true);
    const error = ref(null);
    let timer = null;
    let controller = null;
    let stopped = false;

    const schedule = () => {
      if (timer !== null) clearTimeout(timer);
      if (!stopped) {
        timer = setTimeout(loadJobs, document.hidden ? 15000 : 3000);
      }
    };

    const loadJobs = async () => {
      if (stopped || controller) return;
      if (timer !== null) clearTimeout(timer);
      timer = null;
      controller = new AbortController();
      try {
        const data = await apiClient.get('/jobs', { signal: controller.signal });
        if (stopped) return;
        jobs.value = data.jobs || [];
        error.value = null;
      } catch (err) {
        if (stopped) return;
        error.value = err.requestId ? err.message + ' (Reference: ' + err.requestId + ')' : err.message;
      } finally {
        controller = null;
        if (!stopped) {
          loading.value = false;
          schedule();
        }
      }
    };

    const visibilityChanged = () => {
      if (controller) return;
      if (document.hidden) schedule();
      else loadJobs();
    };

    const progressData = (job) => {
      if (typeof job.progress === 'string') {
        try { return JSON.parse(job.progress); } catch { return null; }
      }
      return job.progress;
    };

    const renderJob = (job) => {
      const progress = progressData(job);
      const percent = progress?.percent_complete;
      const showProgress = typeof percent === 'number' && Number.isFinite(percent);
      const clamped = showProgress ? Math.round(Math.max(0, Math.min(100, percent))) : 0;
      return h('li', { key: job.id, class: 'recent-job border border-gray-300 rounded p-4' }, [
        h('div', { class: 'flex justify-between items-start' }, [
          h('strong', { class: 'font-semibold' }, job.type || 'Job'),
          h('span', { class: 'recent-job-status', 'aria-label': 'Job status' }, job.status),
        ]),
        showProgress && h('div', [
          h('progress', { value: clamped, max: 100, 'aria-label': 'Job progress' }),
          h('span', ' ' + clamped + '%'),
        ]),
        progress?.message && h('p', { class: 'text-sm text-gray-600' }, progress.message),
        job.error_message && h('p', { class: 'text-sm text-red-700' }, job.error_message),
      ]);
    };

    onMounted(() => {
      document.addEventListener('visibilitychange', visibilityChanged);
      loadJobs();
    });
    onUnmounted(() => {
      stopped = true;
      document.removeEventListener('visibilitychange', visibilityChanged);
      if (timer !== null) clearTimeout(timer);
      if (controller) controller.abort();
    });

    return () => h('section', { class: 'recent-jobs mt-6', 'aria-label': 'Recent jobs' }, [
      h('h2', { class: 'text-xl font-semibold text-gray-900 mb-4' }, 'Recent jobs'),
      loading.value
        ? LoadingComponent({ message: 'Loading recent jobs...' })
        : error.value
          ? ErrorComponent({ message: error.value, onRetry: loadJobs })
          : jobs.value.length === 0
            ? EmptyComponent({ title: 'No recent jobs' })
            : h('ul', { class: 'space-y-3' }, jobs.value.map(renderJob)),
    ]);
  },
};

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
        // Fetch all discoverable projects so grouping and local filters never
        // omit projects beyond the catalogue's default page size.
        const loaded = new Map();
        const seenCursors = new Set();
        let cursor = null;
        do {
          const params = cursor ? { cursor } : {};
          const data = await apiClient.get('/projects', { params });
          for (const project of data.items || []) {
            loaded.set(project.id, project);
          }
          cursor = data.next_cursor ?? data.pagination?.next_cursor ?? null;
          if (cursor && seenCursors.has(cursor)) {
            throw new Error('Project pagination returned a repeated cursor');
          }
          if (cursor) seenCursors.add(cursor);
        } while (cursor);
        projects.value = Array.from(loaded.values());
      } catch (err) {
        error.value = err.requestId ? err.message + ' (Reference: ' + err.requestId + ')' : err.message;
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
    const openProject = (event, path) => {
      // Keep native link behavior (new tab, copy link, keyboard activation).
      if (event.defaultPrevented || event.button !== 0 || event.metaKey ||
          event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      window.history.pushState(null, '', path);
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
        if (filterState.value === 'active' && p.state_code === 'archived') return false;
        if (filterState.value === 'archived' && p.state_code !== 'archived') return false;

        // Filter by text
        if (filterText.value) {
          const query = filterText.value.toLowerCase();
          return (p.title || '').toLowerCase().includes(query);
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
      const path = '/projects/' + encodeURIComponent(project.id);
      return h('a', {
        key: project.id,
        href: path,
        class: 'project-card border border-gray-300 rounded-lg p-4 hover:shadow-lg cursor-pointer',
        onClick: (event) => openProject(event, path),
      }, [
        h('div', { class: 'flex justify-between items-start' }, [
          h('div', { class: 'flex-1' }, [
            h('h3', { class: 'text-lg font-semibold text-gray-900' }, project.title || 'Untitled project'),
            project.description && h('p', { class: 'text-sm text-gray-600 mt-1' }, project.description),
          ]),
          project.state_code === 'archived' && h('span', {
            class: 'px-2 py-1 text-xs font-medium bg-gray-200 text-gray-700 rounded',
          }, 'Archived'),
          project.state_code === 'error' && h('span', {
            class: 'px-2 py-1 text-xs font-medium bg-red-100 text-red-700 rounded',
          }, 'Damaged'),
        ]),
        h('div', { class: 'flex justify-between items-center mt-4 text-xs text-gray-500' }, [
          h('span', `Owner: ${project.owner_name || 'Unknown'}`),
          (project.updated_at || project.created_at) && h('span', new Date(project.updated_at || project.created_at).toLocaleDateString()),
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
        message: projects.value.length === 0
          ? 'Create your first project to get started'
          : 'Try changing the search text or filters',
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
     * Report damaged projects. Administrators see every project here, and owners
     * their own.
     */
    const renderDamageNotice = () => {
      const damaged = projects.value.filter(project => project.state_code === 'error');
      if (damaged.length === 0) return null;
      return h('div', { role: 'alert', class: 'mb-6 p-4 bg-red-100 text-red-700 rounded' }, [
        h('p', 'Damaged projects were taken out of use. An administrator must repair them:'),
        h('ul', damaged.map(project => h('li', { key: project.id },
          (project.title || 'Untitled project') + ' (' + project.id + ')'))),
      ]);
    };

    /**
     * Main render function
     */
    const render = () => {
      return h('div', { class: 'home-page' }, [
        renderDamageNotice(),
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
              placeholder: 'Search project titles...',
              'aria-label': 'Search project titles',
              value: filterText.value,
              onInput: (e) => { filterText.value = e.target.value; },
              class: 'w-full px-4 py-2 border border-gray-300 rounded',
            }),
          ]),
          h('div', { class: 'flex gap-2' }, [
            ['all', 'active', 'archived'].map(state => {
              const label = state === 'all' ? 'All' : state === 'active' ? 'Active' : 'Archived';
              return h('button', {
                class: `px-4 py-2 rounded ${
                  filterState.value === state
                    ? 'bg-blue-600 text-white'
                    : 'bg-gray-200 text-gray-700 hover:bg-gray-300'
                }`,
                'aria-pressed': filterState.value === state,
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
        h(RecentJobs),
      ]);
    };

    // Load projects on mount
    onMounted(() => {
      loadProjects();
    });

    return render;
  },
};
