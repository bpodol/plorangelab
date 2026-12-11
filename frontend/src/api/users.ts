import { apiRequest } from './client.ts';

export interface CurrentUserResponse {
  user_id: string;
}

/**
 * Register a new user account.
 *
 * Successful registration does not create an authentication session.
 */
export function register(username: string, password: string): Promise<void> {
  return apiRequest<void>('/api/users', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ username, password }),
    responseType: 'void',
  });
}

/**
 * Authenticate a user and establish a cookie-based session.
 */
export function login(username: string, password: string): Promise<void> {
  return apiRequest<void>('/api/users/login', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ username, password }),
    responseType: 'void',
  });
}

/**
 * Retrieve the identity of the currently authenticated user.
 */
export function getCurrentUser(): Promise<CurrentUserResponse> {
  return apiRequest<CurrentUserResponse>('/api/users/me', {
    method: 'GET',
  });
}

/**
 * Revoke the current authentication session and clear its cookie.
 */
export function logout(): Promise<void> {
  return apiRequest<void>('/api/users/logout', {
    method: 'POST',
    responseType: 'void',
  });
}
