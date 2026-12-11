import { apiRequest } from './client.ts';
import type { Mode, PlayerFilterSnapshot } from '../types.ts';

export interface WorkspaceResponse {
  workspace_id: string;
}

export interface BoardResponse {
  /** Current-street snapshots for all six player slots, in slot order.
   * Empty slots are represented by null.
   */
  players: (PlayerFilterSnapshot | null)[];
}

/**
 * Create a new backend workspace with six empty player slots.
 *
 * @returns The generated workspace identifier.
 */
export function createWorkspace(): Promise<WorkspaceResponse> {
  return apiRequest<WorkspaceResponse>('/api/workspaces', {
    method: 'POST',
  });
}

/**
 * Update or clear the community board for a workspace.
 *
 * The backend recalculates the affected player ranges and
 * preserves compatible street states where possible.
 *
 * @param workspaceId - Identifier of the target workspace.
 * @param board - Concatenated card notation, or null to clear the board.
 * @returns Six slot-aligned player snapshots, with null for empty slots.
 */
export function changeBoard(workspaceId: string, board: string | null): Promise<BoardResponse> {
  return apiRequest<BoardResponse>(`/api/workspaces/${workspaceId}/board`, {
    method: 'PUT',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ board }),
  });
}

export function changeMode(workspaceId: string, mode: Mode): Promise<void> {
  return apiRequest<void>(`/api/workspaces/${workspaceId}/mode`, {
    method: 'PUT',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ mode }),
  });
}
