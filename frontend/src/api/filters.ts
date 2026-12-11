import { apiRequest } from './client';
import type { PlayerFilterSnapshot } from '../types';

export type FilterResource = 'filters' | 'groups';

export interface CreateFilterRequest {
  expression: string;
  name?: string;
  path?: string[];
}

export interface CreateGroupRequest {
  name: string;
  path?: string[];
}

function baseUrl(workspaceId: string, playerId: number): string {
  return `/api/workspaces/${workspaceId}/players/${playerId}`;
}

/**
 * Build a URL identifying a filter or group in the hierarchy.
 *
 * The path contains parent group names, excluding the target node.
 * Nested paths are encoded as repeated query parameters.
 *
 * @param resource - URL resource segment ("filters" or "groups").
 * @param name - Name of the target filter or group.
 * @param path - Ordered parent group names, from root to parent.
 */
function nodeUrl(
  workspaceId: string,
  playerId: number,
  resource: FilterResource,
  name: string,
  path: string[] = [],
): string {
  const url = `${baseUrl(workspaceId, playerId)}/${resource}/${encodeURIComponent(name)}`;

  if (path.length === 0) return url;

  const params = new URLSearchParams();
  path.forEach((group) => params.append('path', group));

  return `${url}?${params.toString()}`;
}

/**
 * Create a filter in the player's active street.
 *
 * The backend evaluates the expression against the street's base
 * range and saves its selection in the specified parent group.
 *
 * @param request - Filter expression, optional name, and parent path.
 * @returns Updated player snapshot containing hand counts,
 * weighted filter coverage, and the complete filter tree.
 */
export function createFilter(
  workspaceId: string,
  playerId: number,
  request: CreateFilterRequest,
): Promise<PlayerFilterSnapshot> {
  return apiRequest<PlayerFilterSnapshot>(`${baseUrl(workspaceId, playerId)}/filters`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

/**
 * Create an empty filter group at the specified parent path.
 *
 * New groups start inactive, including those created inside
 * active groups.
 *
 * @returns Updated player snapshot containing hand counts,
 * weighted filter coverage, and the complete filter tree.
 */
export function createGroup(
  workspaceId: string,
  playerId: number,
  request: CreateGroupRequest,
): Promise<PlayerFilterSnapshot> {
  return apiRequest<PlayerFilterSnapshot>(`${baseUrl(workspaceId, playerId)}/groups`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

/**
 * Activate or deactivate a saved filter or group.
 *
 * Activating a filter also activates its ancestor groups.
 * Activating or deactivating a group recursively updates
 * its descendants.
 *
 * @param resource - Filter or group URL.
 * @param name - Target node name.
 * @param active - Desired activation state.
 * @param path - Parent group hierarchy.
 * @returns Updated player snapshot containing hand counts,
 * weighted filter coverage, and the complete filter tree.
 */
export function setFilterActive(
  workspaceId: string,
  playerId: number,
  resource: FilterResource,
  name: string,
  active: boolean,
  path: string[] = [],
): Promise<PlayerFilterSnapshot> {
  return apiRequest<PlayerFilterSnapshot>(nodeUrl(workspaceId, playerId, resource, name, path), {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ active }),
  });
}

/**
 * Delete a saved filter or group from the active street.
 *
 * Deleting a group also removes all its descendants.
 *
 * @param resource - Filter or group URL.
 * @param name - Target node name.
 * @param path - Parent group hierarchy.
 * @returns Updated player snapshot containing hand counts,
 * weighted filter coverage, and the complete filter tree.
 */
export function deleteFilter(
  workspaceId: string,
  playerId: number,
  resource: FilterResource,
  name: string,
  path: string[] = [],
): Promise<PlayerFilterSnapshot> {
  return apiRequest<PlayerFilterSnapshot>(nodeUrl(workspaceId, playerId, resource, name, path), {
    method: 'DELETE',
  });
}

/**
 * Deactivate all filters and groups in the player's active street.
 *
 * Preserves their definitions and hierarchy while restoring
 * the effective range to the street's unfiltered base range.
 *
 * @returns Updated player snapshot containing hand counts,
 * weighted filter coverage, and the complete filter tree.
 */
export function clearFilters(workspaceId: string, playerId: number): Promise<PlayerFilterSnapshot> {
  return apiRequest<PlayerFilterSnapshot>(`${baseUrl(workspaceId, playerId)}/filters/clear`, {
    method: 'POST',
  });
}
