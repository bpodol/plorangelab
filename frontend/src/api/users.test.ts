import { afterEach, expect, test, vi } from 'vitest';
import { apiRequest } from './client.ts';
import { register, login, getCurrentUser, logout } from './users.ts';

vi.mock('./client.ts', () => ({
  apiRequest: vi.fn(),
}));

afterEach(() => {
  vi.resetAllMocks();
});

test('registers a user with the supplied credentials', async () => {
  vi.mocked(apiRequest).mockResolvedValue(undefined);

  const result = await register('testuser', 'password123');

  expect(apiRequest).toHaveBeenCalledExactlyOnceWith('/api/users', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      username: 'testuser',
      password: 'password123',
    }),
    responseType: 'void',
  });

  expect(result).toBeUndefined();
});

test('logs in with the supplied credentials', async () => {
  vi.mocked(apiRequest).mockResolvedValue(undefined);

  const result = await login('testuser', 'password123');

  expect(apiRequest).toHaveBeenCalledExactlyOnceWith('/api/users/login', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      username: 'testuser',
      password: 'password123',
    }),
    responseType: 'void',
  });

  expect(result).toBeUndefined();
});

test('returns the current authenticated user', async () => {
  const response = {
    user_id: '123e4567-e89b-12d3-a456-426614174000',
  };

  vi.mocked(apiRequest).mockResolvedValue(response);

  const result = await getCurrentUser();

  expect(apiRequest).toHaveBeenCalledExactlyOnceWith('/api/users/me', {
    method: 'GET',
  });

  expect(result).toEqual(response);
});

test('logs out the current user', async () => {
  vi.mocked(apiRequest).mockResolvedValue(undefined);

  const result = await logout();

  expect(apiRequest).toHaveBeenCalledExactlyOnceWith('/api/users/logout', {
    method: 'POST',
    responseType: 'void',
  });

  expect(result).toBeUndefined();
});
