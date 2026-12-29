/**
 * Project workspace page with tabs for different sections.
 */

import { defineComponent, h, ref, onMounted, watch } from '/frontend/vendor/vue.runtime.esm-browser.prod.js';


/** Project audit trail from the real catalogue-backed change log. */
const ProjectAuditLog = defineComponent({
  props: ['projectId', 'apiClient', 'revision'],
  setup(props) {
    const entries = ref([]);
    const error = ref(null);
    const loading = ref(true);
    const offset = ref(0);
    const total = ref(0);
    const limit = 50;

    const load = async (start = 0) => {
      loading.value = true;
      error.value = null;
      try {
        const response = await props.apiClient.get(
          '/projects/' + encodeURIComponent(props.projectId) + '/audit-events',
          { params: { offset: start, limit } },
        );
        entries.value = response.items || [];
        offset.value = start;
        total.value = response.pagination?.total || 0;
      } catch (err) {
        error.value = err.message;
      } finally {
        loading.value = false;
      }
    };
    onMounted(() => load());
    watch(() => props.revision, () => load());

    return () => h('section', { class: 'card project-audit-log' }, [
      h('h2', 'Project Change Log'),
      loading.value
        ? h('p', 'Loading history...')
        : error.value
          ? h('div', [h('p', { role: 'alert' }, error.value),
            h('button', { type: 'button', onClick: () => load(offset.value) }, 'Retry history')])
          : entries.value.length === 0
            ? h('p', 'No project changes recorded.')
            : h('ul', entries.value.map(entry => h('li', { key: entry.id }, [
              h('p', [entry.action + ' · ', entry.actor_user_id || 'System', ' · ', entry.created_at]),
              entry.details && h('pre', { class: 'whitespace-pre-wrap' }, entry.details),
            ]))),
      !loading.value && !error.value && h('div', [
        h('button', { type: 'button', disabled: offset.value === 0,
          onClick: () => load(Math.max(0, offset.value - limit)) }, 'Previous history'),
        h('button', { type: 'button', disabled: offset.value + limit >= total.value,
          onClick: () => load(offset.value + limit) }, 'Next history'),
      ]),
    ]);
  },
});

/**
 * Sharing Tab Component
 */
const SharingTab = defineComponent({
  name: 'SharingTab',
  props: ['projectId', 'apiClient'],
  setup({ projectId, apiClient }) {
  const sharingPath = '/api/v1/projects/' + encodeURIComponent(projectId) + '/sharing';
  const visibility = ref('none');
  const acl = ref([]);
  const effectivePerms = ref([]);
  const userSearchTerm = ref('');
  const userSearchResults = ref([]);
  const showPublicEditWarning = ref(false);
  const selectedNewRole = ref('viewer');
  const selectedNewUserId = ref('');
  const auditRevision = ref(0);
  const sharingError = ref('');
  const choiceKey = ref(0);

  const showError = (error) => {
    sharingError.value = error.requestId
      ? error.message + ' (Reference: ' + error.requestId + ')' : error.message;
  };

  // The browser moves a radio button by itself. Rebuild the buttons to show the
  // saved visibility again.
  const resetChoice = () => { choiceKey.value++; };

  const loadSharing = async () => {
    try {
      const response = await apiClient.get(sharingPath);
      visibility.value = response.visibility;
      acl.value = response.acl || [];
      effectivePerms.value = response.effective_permissions || [];
    } catch (error) {
      showError(error);
    }
  };

  const updateVisibility = async (newVisibility, confirmed = false) => {
    sharingError.value = '';
    try {
      if (newVisibility === 'editor' && visibility.value !== 'editor' && !confirmed) {
        showPublicEditWarning.value = true;
        selectedNewRole.value = newVisibility;
        return;
      }
      
      await apiClient.put(sharingPath, {
        visibility: newVisibility,
        public_edit_confirmation: confirmed || visibility.value === 'editor',
      });
      visibility.value = newVisibility;
      showPublicEditWarning.value = false;
      await loadSharing();
      auditRevision.value++;
    } catch (error) {
      showPublicEditWarning.value = false;
      resetChoice();
      showError(error);
    }
  };

  const searchUsers = async () => {
    if (!userSearchTerm.value || userSearchTerm.value.length < 2) {
      userSearchResults.value = [];
      return;
    }

    try {
      const response = await apiClient.get('/api/v1/users/lookup', {
        params: { q: userSearchTerm.value, limit: 10 },
      });
      userSearchResults.value = response.items || [];
    } catch (error) {
      userSearchResults.value = [];
      showError(error);
    }
  };

  const addACLEntry = async (userId, role) => {
    sharingError.value = '';
    try {
      const newAcl = acl.value.map(e => ({
        user_id: e.user_id,
        role: e.role,
      }));
      
      // Add or update entry
      const existingIndex = newAcl.findIndex(e => e.user_id === userId);
      if (existingIndex >= 0) {
        newAcl[existingIndex].role = role;
      } else {
        newAcl.push({ user_id: userId, role });
      }

      await apiClient.put(sharingPath, {
        acl: newAcl,
      });
      
      userSearchTerm.value = '';
      userSearchResults.value = [];
      await loadSharing();
      auditRevision.value++;
    } catch (error) {
      showError(error);
    }
  };

  const removeACLEntry = async (userId) => {
    sharingError.value = '';
    try {
      const newAcl = acl.value
        .filter(e => e.user_id !== userId)
        .map(e => ({
          user_id: e.user_id,
          role: e.role,
        }));

      await apiClient.put(sharingPath, {
        acl: newAcl,
      });
      
      await loadSharing();
      auditRevision.value++;
    } catch (error) {
      showError(error);
    }
  };

  onMounted(loadSharing);

  return () => h('div', { class: 'sharing-tab' }, [
    sharingError.value && h('p', { role: 'alert', class: 'text-red-700' }, sharingError.value),
    // Visibility Selector
    h('section', { class: 'card' }, [
      h('h2', 'Visibility'),
      h('p', { class: 'text-muted' }, 'Control who can discover this project'),
      h('div', { key: choiceKey.value, class: 'visibility-options' }, [
        h('label', [
          h('input', {
            type: 'radio',
            name: 'visibility',
            value: 'none',
            checked: visibility.value === 'none',
            onChange: () => updateVisibility('none'),
          }),
          ' Private (owner only)',
        ]),
        h('label', [
          h('input', {
            type: 'radio',
            name: 'visibility',
            value: 'viewer',
            checked: visibility.value === 'viewer',
            onChange: () => updateVisibility('viewer'),
          }),
          ' Public view (anyone can read)',
        ]),
        h('label', [
          h('input', {
            type: 'radio',
            name: 'visibility',
            value: 'editor',
            checked: visibility.value === 'editor',
            onChange: () => updateVisibility('editor'),
          }),
          ' Public edit (anyone can edit)',
        ]),
      ]),
    ]),

    // Public Edit Warning
    showPublicEditWarning.value && h('div', { class: 'warning-dialog' }, [
      h('h3', 'Make Project Public for Editing?'),
      h('p', 'Anyone with access to this installation will be able to modify this project.'),
      h('div', { class: 'dialog-actions' }, [
        h('button', {
          onClick: () => {
            showPublicEditWarning.value = false;
            selectedNewRole.value = '';
            resetChoice();
          },
        }, 'Cancel'),
        h('button', {
          class: 'btn-primary',
          onClick: () => updateVisibility('editor', true),
        }, 'Confirm'),
      ]),
    ]),

    // ACL Management
    h('section', { class: 'card' }, [
      h('h2', 'Per-User Access'),
      h('p', { class: 'text-muted' }, 'Grant or deny access for specific users'),
      
      // User Search
      h('div', { class: 'search-box' }, [
        h('input', {
          type: 'text',
          placeholder: 'Search for user...',
          value: userSearchTerm.value,
          onInput: (e) => {
            userSearchTerm.value = e.target.value;
            searchUsers();
          },
        }),
        userSearchResults.value.length > 0 && h('ul', { class: 'search-results' }, [
          ...userSearchResults.value.map(user =>
            h('li', { key: user.id }, [
              h('div', { class: 'user-item' }, [
                h('span', user.username),
                h('select', {
                  value: '',
                  onChange: (e) => { if (e.target.value) addACLEntry(user.id, e.target.value); },
                }, [
                  h('option', { value: '', disabled: true }, 'Select access'),
                  h('option', { value: 'viewer' }, 'Viewer'),
                  h('option', { value: 'editor' }, 'Editor'),
                  h('option', { value: 'deny' }, 'Deny'),
                ]),
              ]),
            ])
          ),
        ]),
      ]),

      // Current ACL
      acl.value.length > 0 && h('div', { class: 'acl-list' }, [
        h('h3', 'Current Access'),
        h('ul', [
          ...acl.value.map(entry =>
            h('li', { key: entry.user_id }, [
              h('div', { class: 'acl-item' }, [
                h('span', entry.user_id),
                h('span', { class: 'role-badge' }, entry.role),
                h('button', {
                  onClick: () => removeACLEntry(entry.user_id),
                }, '✕'),
              ]),
            ])
          ),
        ]),
      ]),
    ]),

    // Effective Permissions
    h('section', { class: 'card' }, [
      h('h2', 'Effective Permissions Preview'),
      h('p', { class: 'text-muted' }, 'How the access rules resolve for each user'),
      h('table', { class: 'permissions-table' }, [
        h('thead', [
          h('tr', [
            h('th', 'User'),
            h('th', 'Access Level'),
            h('th', 'Rule'),
          ]),
        ]),
        h('tbody', [
          ...effectivePerms.value.map(perm =>
            h('tr', { key: perm.user_id }, [
              h('td', perm.username),
              h('td', perm.access_level),
              h('td', { class: 'text-muted' }, perm.rule),
            ])
          ),
        ]),
      ]),
    ]),
    h(ProjectAuditLog, { projectId, apiClient, revision: auditRevision.value }),
  ]);
  },
});

const detailFields = [
  ['title', 'Title', 'input'],
  ['description', 'Description', 'textarea'],
  ['objectives', 'Aims and objectives', 'textarea'],
  ['research_questions', 'Research questions', 'textarea'],
];

/** Form that edits the project details of one revision. */
const EditDetailsForm = defineComponent({
  name: 'EditDetailsForm',
  props: ['project', 'apiClient'],
  emits: ['saved', 'cancel', 'reload'],
  setup(props, { emit }) {
    // The revision is part of the edit: text typed over an older version must not
    // replace a newer one.
    const { revision } = props.project;
    const values = ref(Object.fromEntries(
      detailFields.map(([field]) => [field, props.project[field] || ''])));
    const error = ref('');
    const outdated = ref(false);
    const saving = ref(false);

    const save = async (event) => {
      event.preventDefault();
      if (saving.value || outdated.value) return;
      saving.value = true;
      error.value = '';
      try {
        const body = { title: values.value.title };
        for (const [field] of detailFields.slice(1)) body[field] = values.value[field] || null;
        emit('saved', await props.apiClient.patch(
          '/projects/' + encodeURIComponent(props.project.id), body,
          { headers: { 'If-Match': 'W/"' + revision + '"' } },
        ));
      } catch (err) {
        outdated.value = err.code === 'CONFLICT' && Boolean(err.details?.current_etag);
        error.value = outdated.value
          ? 'This project was changed by someone else while you were editing. Your changes ' +
            'are not saved. Copy what you want to keep before loading the current version.'
          : err.requestId ? err.message + ' (Reference: ' + err.requestId + ')' : err.message;
      } finally {
        saving.value = false;
      }
    };

    return () => h('form', { class: 'edit-details', onSubmit: save }, [
      error.value && h('p', { role: 'alert', class: 'mb-4 text-red-700' }, error.value),
      ...detailFields.map(([field, label, element]) => h('div', { key: field, class: 'mb-4' }, [
        h('label', { for: 'edit-' + field, class: 'block text-sm font-medium' }, label),
        h(element, {
          id: 'edit-' + field,
          value: values.value[field],
          disabled: saving.value,
          ...(element === 'textarea' ? { rows: 4 } : { type: 'text', required: true, maxlength: 512 }),
          class: 'w-full px-4 py-2 border border-gray-300 rounded',
          onInput: (event) => { values.value[field] = event.target.value; },
        }),
      ])),
      outdated.value
        ? h('button', { type: 'button', onClick: () => emit('reload') }, 'Discard my changes')
        : h('button', { type: 'submit', disabled: saving.value },
          saving.value ? 'Saving...' : 'Save details'),
      h('button', { type: 'button', disabled: saving.value, onClick: () => emit('cancel') }, 'Cancel'),
    ]);
  },
});

/**
 * Project workspace page
 */
export const ProjectWorkspacePage = defineComponent({
  name: 'ProjectWorkspacePage',
  props: ['projectId', 'apiClient'],
  setup(props) {
  const { projectId, apiClient } = props;
  const currentTab = ref('overview');
  const project = ref(null);
  const loading = ref(true);
  const error = ref(null);
  const actionError = ref(null);
  const actionPending = ref(false);
  const deleteDialog = ref(false);
  const confirmTitle = ref('');
  const editing = ref(false);

  // Load project details
  const loadProject = async () => {
    loading.value = true;
    error.value = null;
    try {
      project.value = await apiClient.get('/projects/' + encodeURIComponent(projectId));
    } catch (err) {
      error.value = err.message;
      console.error('Failed to load project:', err);
    } finally {
      loading.value = false;
    }
  };

  // Render overview tab
  const renderOverviewTab = () => {
    if (loading.value) {
      return h('div', { class: 'p-4 text-gray-600' }, 'Loading...');
    }

    if (error.value) {
      return h('div', { class: 'p-4' }, [
        h('p', { role: 'alert' }, error.value),
        h('button', { type: 'button', onClick: loadProject }, 'Retry'),
      ]);
    }
    if (!project.value) {
      return h('div', { class: 'p-4 text-gray-600' }, 'No project data');
    }

    const canEdit = project.value.state_code === 'ready' &&
      ['editor', 'owner', 'admin'].includes(project.value.access_level);

    if (canEdit && editing.value) {
      return h(EditDetailsForm, {
        project: project.value,
        apiClient,
        onSaved: (saved) => { project.value = saved; editing.value = false; },
        onCancel: () => { editing.value = false; },
        onReload: () => { editing.value = false; loadProject(); },
      });
    }

    return h('div', { class: 'project-overview' }, [
      canEdit && h('button', { type: 'button', onClick: () => { editing.value = true; } }, 'Edit details'),
      h('div', { class: 'mb-8' }, [
        h('h2', { class: 'text-2xl font-bold text-gray-900 mb-4' }, project.value.title),
        project.value.description && h('p', { class: 'text-gray-600 mb-4' }, project.value.description),
        project.value.objectives && h('p', { class: 'text-gray-600 mb-4' }, project.value.objectives),
        project.value.research_questions && h('p', { class: 'text-gray-600' }, project.value.research_questions),
      ]),

      h('div', { class: 'bg-gray-50 p-4 rounded-lg' }, [
        h('div', { class: 'grid grid-cols-2 md:grid-cols-4 gap-4' }, [
          h('div', [
            h('p', { class: 'text-sm text-gray-600' }, 'Owner'),
            h('p', { class: 'text-lg font-semibold text-gray-900' }, project.value.owner_name || 'Unknown'),
          ]),
          h('div', [
            h('p', { class: 'text-sm text-gray-600' }, 'State'),
            h('p', { class: 'text-lg font-semibold text-gray-900' }, project.value.state_code),
          ]),
          h('div', [
            h('p', { class: 'text-sm text-gray-600' }, 'Created'),
            h('p', { class: 'text-lg font-semibold text-gray-900' }, new Date(project.value.created_at).toLocaleDateString()),
          ]),
          h('div', [
            h('p', { class: 'text-sm text-gray-600' }, 'Updated'),
            h('p', { class: 'text-lg font-semibold text-gray-900' }, new Date(project.value.updated_at).toLocaleDateString()),
          ]),
        ]),
      ]),
    ]);
  };

  onMounted(loadProject);

  // Render history/settings tab
  const renderHistorySettingsTab = () => {
    if (!project.value) {
      return h('div', { class: 'p-4 text-gray-600' }, 'No project data');
    }

    const isArchived = project.value.state_code === 'archived';
    const isDeleting = project.value.state_code === 'deleting';

    return h('div', { class: 'history-settings-tab' }, [
      h('h3', { class: 'text-xl font-bold text-gray-900 mb-6' }, 'Project Actions'),
      actionError.value && h('p', { role: 'alert', class: 'text-red-700' }, actionError.value),
      
      h('div', { class: 'space-y-3' }, [
        !isArchived && !isDeleting && h('button', {
          class: 'w-full text-left px-4 py-2 bg-gray-100 hover:bg-gray-200 rounded-lg text-gray-900',
          onClick: archiveProject,
          disabled: actionPending.value,
        }, 'Archive Project'),
        
        isArchived && !isDeleting && h('button', {
          class: 'w-full text-left px-4 py-2 bg-gray-100 hover:bg-gray-200 rounded-lg text-gray-900',
          onClick: unarchiveProject,
          disabled: actionPending.value,
        }, 'Unarchive Project'),

        !isDeleting && h('button', {
          class: 'w-full text-left px-4 py-2 bg-red-100 hover:bg-red-200 text-red-700 rounded-lg',
          onClick: () => { confirmTitle.value = ""; deleteDialog.value = true; },
          disabled: actionPending.value,
        }, 'Delete Project'),
      ]),
      deleteDialog.value && h('section', { role: 'dialog', 'aria-label': 'Confirm project deletion', class: 'border border-gray-300 rounded p-4 mt-4' }, [
        h('h4', 'Delete "' + project.value.title + '"?'),
        h('p', 'Export is not yet available. Cancel deletion if you need a copy of the project.'),
        h('button', { disabled: true, type: 'button' }, 'Export Project (unavailable)'),
        h('label', { for: 'confirm-project-title' }, 'Type the project title to confirm'),
        h('input', { id: 'confirm-project-title', type: 'text', value: confirmTitle.value,
          onInput: (event) => { confirmTitle.value = event.target.value; } }),
        h('button', { type: 'button', disabled: actionPending.value,
          onClick: () => { deleteDialog.value = false; } }, 'Cancel'),
        h('button', { type: 'button', disabled: actionPending.value || confirmTitle.value !== project.value.title,
          onClick: deleteProject }, actionPending.value ? 'Deleting...' : 'Confirm Delete'),
      ]),
    ]);
  };

  const projectPath = '/projects/' + encodeURIComponent(projectId);
  const formatActionError = (err) =>
    err.requestId ? err.message + ' (Reference: ' + err.requestId + ')' : err.message;

  const runStateAction = async (action) => {
    if (actionPending.value) return;
    actionError.value = null;
    actionPending.value = true;
    try {
      project.value = await apiClient.post(projectPath + '/' + action);
      await loadProject();
    } catch (err) {
      actionError.value = formatActionError(err);
    } finally {
      actionPending.value = false;
    }
  };

  const archiveProject = () => {
    if (confirm('Archive "' + project.value.title + '"?')) runStateAction('archive');
  };

  const unarchiveProject = () => runStateAction('unarchive');

  const deleteProject = async () => {
    if (actionPending.value || confirmTitle.value !== project.value.title) return;
    actionError.value = null;
    actionPending.value = true;
    try {
      await apiClient.delete(projectPath, { params: { confirm: true } });
      deleteDialog.value = false;
      window.history.pushState(null, '', '/');
      window.dispatchEvent(new PopStateEvent('popstate'));
    } catch (err) {
      actionError.value = formatActionError(err);
    } finally {
      actionPending.value = false;
    }
  };

  const showTab = (tab) => {
    if (tab === currentTab.value) return;
    currentTab.value = tab;
    editing.value = false;
  };

  return () => h('div', { class: 'project-workspace' }, [
    // Tab Navigation
    h('nav', { class: 'tabs' }, [
      h('button', {
        class: currentTab.value === 'overview' ? 'tab-active' : '',
        onClick: () => showTab('overview'),
      }, 'Overview'),
      h('button', {
        class: currentTab.value === 'sharing' ? 'tab-active' : '',
        onClick: () => showTab('sharing'),
      }, 'Sharing'),
      h('button', {
        class: currentTab.value === 'history' ? 'tab-active' : '',
        onClick: () => showTab('history'),
      }, 'History & Settings'),
    ]),

    // Tab Content
    h('div', { class: 'tab-content' }, [
      currentTab.value === 'overview' && renderOverviewTab(),
      currentTab.value === 'sharing' && h(SharingTab, { projectId, apiClient }),
      currentTab.value === 'history' && renderHistorySettingsTab(),
      currentTab.value === 'history' && h(ProjectAuditLog, { projectId, apiClient, revision: project.value?.updated_at }),
    ]),
  ]);
  },
});

export default ProjectWorkspacePage;
