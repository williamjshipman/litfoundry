/**
 * Axios-based API client for LitFoundry.
 * 
 * Features:
 * - Same-origin requests only
 * - Automatic CSRF header attachment
 * - Typed error handling
 * - Session refresh on 401 (one retry), one tab at a time
 * - Request tracking
 */

/**
 * API Error class
 */
export class ApiError extends Error {
  constructor(code, message, status, requestId, details = {}) {
    super(message);
    this.code = code;
    this.status = status;
    this.requestId = requestId;
    this.details = details;
    this.name = 'ApiError';
  }
}

/**
 * API client class using Axios
 */
export class ApiClient {
  constructor() {
    this.baseURL = '/api/v1';
    this.refreshRequest = null;
    this.instance = window.axios.create({
      baseURL: this.baseURL,
      withCredentials: true,
    });

    this.setupInterceptors();
  }

  /**
   * Get CSRF token from DOM (set by server)
   */
  getCSRFToken(refresh = false) {
    const cookieName = refresh ? 'csrf_refresh_token' : 'csrf_access_token';
    for (const cookie of document.cookie.split(';')) {
      const [name, ...value] = cookie.trim().split('=');
      if (name === cookieName) return decodeURIComponent(value.join('='));
    }

    // Legacy deployments can provide the access CSRF value in a meta tag.
    if (!refresh) {
      const meta = document.querySelector('meta[name="csrf-token"]');
      if (meta) return meta.getAttribute('content');
      for (const cookie of document.cookie.split(';')) {
        const [name, ...value] = cookie.trim().split('=');
        if (name === 'csrf_token') return decodeURIComponent(value.join('='));
      }
    }

    return null;
  }

  redirectToSignIn() {
    if (window.location.pathname === '/sign-in') return;
    const returnPath = window.location.pathname + window.location.search;
    window.location.href = '/sign-in?return_to=' + encodeURIComponent(returnPath);
  }

  /**
   * Renew the session, once for all requests and tabs that need it.
   *
   * Tabs share the refresh cookie, and the server treats a second use of the same
   * token as theft. The lock makes tabs take turns, so that each sends the newest
   * token. Browsers only offer it to secure pages (HTTPS or localhost).
   */
  refreshSession() {
    if (!this.refreshRequest) {
      const staleToken = this.getCSRFToken(true);
      const refresh = async () => {
        // Another tab may have renewed the session while this one waited.
        if (staleToken && this.getCSRFToken(true) !== staleToken) return;
        await this.instance.post('/auth/refresh', {}, { _skipAuthRefresh: true });
      };
      this.refreshRequest = (navigator.locks
        ? navigator.locks.request('litfoundry-session-refresh', refresh)
        : refresh()
      ).finally(() => { this.refreshRequest = null; });
    }
    return this.refreshRequest;
  }

  /**
   * Setup Axios interceptors
   */
  setupInterceptors() {
    // Request interceptor: add CSRF token
    this.instance.interceptors.request.use((config) => {
      // Accept legacy callers that include the API prefix without duplicating it.
      let path = config.url || '';
      if (path.startsWith(this.baseURL + '/')) path = path.slice(this.baseURL.length);
      if (!path.startsWith('/') || path.startsWith('//') ||
          !new URL(this.baseURL + path, window.location.origin).pathname.startsWith(this.baseURL + '/')) {
        throw new Error('API requests must target the same-origin API');
      }
      config.baseURL = this.baseURL;
      config.url = path;
      if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(config.method.toUpperCase())) {
        const csrfToken = this.getCSRFToken(path === '/auth/refresh');
        if (csrfToken) {
          config.headers['X-CSRF-TOKEN'] = csrfToken;
        } else {
          delete config.headers['X-CSRF-TOKEN'];
        }
      }
      return config;
    });

    // Response interceptor: handle errors and session refresh.
    this.instance.interceptors.response.use(
      (response) => response,
      async (error) => {
        const config = error.config;
        // Login failures are credentials errors, never expired-session errors.
        if (config?.url?.split('?')[0] === '/auth/login') {
          throw this.parseError(error);
        }
        if (!config?._skipAuthRefresh && error.response?.status === 403 &&
            error.response?.data?.details?.detail === 'PASSWORD_CHANGE_REQUIRED' &&
            window.location.pathname !== '/password-change') {
          window.location.href = '/password-change';
          throw this.parseError(error);
        }
        if (error.response?.status === 401 && config && !config._skipAuthRefresh) {
          if (config._retried) {
            this.redirectToSignIn();
            throw this.parseError(error);
          }

          config._retried = true;
          try {
            await this.refreshSession();
          } catch (refreshError) {
            this.redirectToSignIn();
            throw this.parseError(refreshError);
          }
          return this.instance(config);
        }

        throw this.parseError(error);
      }
    );
  }

  /**
   * Parse error response into ApiError
   */
  parseError(error) {
    if (error instanceof ApiError) return error;
    if (error.response?.data) {
      const { code, message, request_id, details } = error.response.data;
      return new ApiError(
        code || 'UNKNOWN_ERROR',
        message || 'An error occurred',
        error.response.status,
        request_id,
        details
      );
    }

    return new ApiError(
      'NETWORK_ERROR',
      error.message || 'Network error',
      0,
      null
    );
  }

  /**
   * GET request
   */
  async get(path, config = {}) {
    try {
      const response = await this.instance.get(path, config);
      return response.data;
    } catch (error) {
      throw this.parseError(error);
    }
  }

  /**
   * POST request
   */
  async post(path, data = {}, config = {}) {
    try {
      const response = await this.instance.post(path, data, config);
      return response.data;
    } catch (error) {
      throw this.parseError(error);
    }
  }

  /**
   * PUT request
   */
  async put(path, data = {}, config = {}) {
    try {
      const response = await this.instance.put(path, data, config);
      return response.data;
    } catch (error) {
      throw this.parseError(error);
    }
  }

  /**
   * PATCH request
   */
  async patch(path, data = {}, config = {}) {
    try {
      const response = await this.instance.patch(path, data, config);
      return response.data;
    } catch (error) {
      throw this.parseError(error);
    }
  }

  /**
   * DELETE request
   */
  async delete(path, config = {}) {
    try {
      const response = await this.instance.delete(path, config);
      return response.data;
    } catch (error) {
      throw this.parseError(error);
    }
  }
}

// Export singleton instance
export const apiClient = new ApiClient();
