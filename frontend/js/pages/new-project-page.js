/**
 * New project wizard page.
 * Collects project title, aims, and research questions, then creates the project.
 */

import { h, ref, onMounted } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';
import { LoadingComponent, EmptyComponent, ErrorComponent } from '../components.js';

export default {
  name: 'NewProjectPage',
  setup() {
    const step = ref('details'); // details, creating, created
    const loading = ref(false);
    const error = ref(null);
    
    // Form state
    const title = ref('');
    const aims = ref('');
    const researchQuestions = ref('');
    
    // Result state
    const createdProjectId = ref(null);

    /**
     * Create the project
     */
    const createProject = async () => {
      if (!title.value.trim()) {
        error.value = 'Project title is required';
        return;
      }

      loading.value = true;
      error.value = null;
      
      try {
        const response = await fetch('/api/v1/projects', {
          method: 'POST',
          credentials: 'include',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            title: title.value,
            description: aims.value,
            research_questions: researchQuestions.value,
          }),
        });

        if (!response.ok) {
          const data = await response.json();
          throw new Error(data.message || 'Failed to create project');
        }

        const data = await response.json();
        createdProjectId.value = data.id;
        step.value = 'created';
        
        // Navigate to the project after a brief delay
        setTimeout(() => {
          window.history.pushState(null, '', `/projects/${data.id}`);
          window.dispatchEvent(new PopStateEvent('popstate'));
        }, 1000);
      } catch (err) {
        error.value = err.message;
        console.error('Failed to create project:', err);
      } finally {
        loading.value = false;
      }
    };

    /**
     * Go back to home
     */
    const goHome = () => {
      window.history.pushState(null, '', '/');
      window.dispatchEvent(new PopStateEvent('popstate'));
    };

    /**
     * Render the details form
     */
    const renderDetailsForm = () => {
      return h('div', { class: 'new-project-wizard max-w-2xl mx-auto' }, [
        h('div', { class: 'bg-white rounded-lg shadow p-6' }, [
          h('h1', { class: 'text-3xl font-bold text-gray-900 mb-6' }, 'Create a New Project'),
          
          // Title field
          h('div', { class: 'mb-6' }, [
            h('label', { class: 'block text-sm font-medium text-gray-700 mb-2' }, 'Project Title *'),
            h('input', {
              type: 'text',
              placeholder: 'e.g., Systematic Review of Digital Twins in Manufacturing',
              value: title.value,
              onInput: (e) => { title.value = e.target.value; },
              class: 'w-full px-4 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent',
              disabled: loading.value,
            }),
          ]),

          // Aims field
          h('div', { class: 'mb-6' }, [
            h('label', { class: 'block text-sm font-medium text-gray-700 mb-2' }, 'Aims and Objectives'),
            h('textarea', {
              placeholder: 'Describe the aims and objectives of this research...',
              value: aims.value,
              onInput: (e) => { aims.value = e.target.value; },
              rows: '4',
              class: 'w-full px-4 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent',
              disabled: loading.value,
            }),
          ]),

          // Research questions field
          h('div', { class: 'mb-6' }, [
            h('label', { class: 'block text-sm font-medium text-gray-700 mb-2' }, 'Research Questions'),
            h('textarea', {
              placeholder: 'List the research questions that will guide this review...',
              value: researchQuestions.value,
              onInput: (e) => { researchQuestions.value = e.target.value; },
              rows: '4',
              class: 'w-full px-4 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent',
              disabled: loading.value,
            }),
          ]),

          // Error message
          error.value && h('div', { class: 'mb-6 p-4 bg-red-100 text-red-700 rounded-lg' }, error.value),

          // Buttons
          h('div', { class: 'flex gap-4 justify-end' }, [
            h('button', {
              class: 'px-6 py-2 border border-gray-300 text-gray-700 rounded-lg hover:bg-gray-50',
              onClick: goHome,
              disabled: loading.value,
            }, 'Cancel'),
            h('button', {
              class: `px-6 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 ${loading.value ? 'opacity-50 cursor-not-allowed' : ''}`,
              onClick: createProject,
              disabled: loading.value,
            }, loading.value ? 'Creating...' : 'Create Project'),
          ]),
        ]),
      ]);
    };

    /**
     * Render success state
     */
    const renderSuccess = () => {
      return h('div', { class: 'new-project-wizard max-w-2xl mx-auto' }, [
        h('div', { class: 'bg-white rounded-lg shadow p-6 text-center' }, [
          h('div', { class: 'text-green-600 text-5xl mb-4' }, '✓'),
          h('h2', { class: 'text-2xl font-bold text-gray-900 mb-2' }, 'Project Created!'),
          h('p', { class: 'text-gray-600 mb-6' }, 'Opening your new project...'),
        ]),
      ]);
    };

    /**
     * Main render function
     */
    const render = () => {
      if (step.value === 'created') {
        return renderSuccess();
      }

      return renderDetailsForm();
    };

    return render;
  },
};
