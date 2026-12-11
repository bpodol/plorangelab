import { useState, useEffect, useCallback, useRef } from 'react';
import { createWorkspace, changeBoard, changeMode } from './api/workspaces';
import { BoardInput } from './components/BoardInput';
import { PlayerRangeInput } from './components/PlayerRangeInput';
import { EquityPanel } from './components/EquityPanel';
import { usePlayerRanges } from './hooks/usePlayerRanges';
import { useEquitySSE } from './hooks/useEquitySSE';
import { FilterPanel } from './components/FilterPanel';

/**
 * Coordinate the frontend's workspace, player, board, and equity workflows.
 *
 * Owns application-level state for the active workspace, community
 * board input, PLO mode, loading indicators, and feedback messages.
 *
 * Delegates player range management to usePlayerRanges() and equity
 * calculation state to useEquitySSE().
 *
 * Connects these hooks to presentational components and coordinates
 * operations that affect multiple parts of the application.
 *
 * @remarks
 * Automatically creates a backend workspace on mount and allows
 * manual retries if initialization fails.
 *
 * Workspace creation and board application use independent loading
 * states and communicate through REST API clients.
 *
 * Child components receive state and callbacks through props
 * rather than communicating directly with the backend.
 */
function App() {
  const [board, setBoard] = useState('');
  const [workspaceId, setWorkspaceId] = useState<string | null>(null);
  const [isCreatingWorkspace, setIsCreatingWorkspace] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [boardMessage, setBoardMessage] = useState<string | null>(null);
  const [isApplyingBoard, setIsApplyingBoard] = useState(false);
  const [mode, setMode] = useState<4 | 5>(4);
  const [isChangingMode, setIsChangingMode] = useState(false);
  const { equityStatus, equityMessage, equityError, startEquity, cancelEquity } =
    useEquitySSE(workspaceId);
  const {
    players,
    applyBoardSnapshots,
    updatePlayer,
    handleAddRange,
    handleDeleteRange,
    addFilter,
    addGroup,
    toggleFilterActive,
    removeFilter,
    clearAllFilters,
  } = usePlayerRanges(workspaceId);

  /**
   * Create a backend workspace on application startup or manual retry.
   *
   * Tracks workspace creation independently of board updates.
   * On success, stores the workspace ID to enable backend communication.
   * On failure, stores the error for display with a Retry button.
   */
  const handleCreateWorkspace = useCallback(async () => {
    setIsCreatingWorkspace(true);
    setError(null);

    try {
      const workspace = await createWorkspace();
      setWorkspaceId(workspace.workspace_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unknown error');
    } finally {
      setIsCreatingWorkspace(false);
    }
  }, []);

  /**
   * Automatically create a workspace when the app mounts.
   *
   * The ref prevents duplicate requests caused by React Strict Mode
   * re-running effects in development. Failed requests can still
   * be retried manually through handleCreateWorkspace().
   */
  const workspaceRequested = useRef(false);

  useEffect(() => {
    if (workspaceRequested.current) return;

    workspaceRequested.current = true;
    void handleCreateWorkspace();
  }, [handleCreateWorkspace]);

  /**
   * Apply the current board input to the backend workspace.
   *
   * Trims the entered board expression and converts an empty
   * string to null, which requests clearing the board.
   *
   * On success, synchronizes player hand counts with the backend
   * response and displays confirmation feedback.
   *
   * On failure, preserves the existing hand counts and displays
   * the returned error.
   *
   * @remarks
   * The input is not validated locally. Board notation validation
   * and street transitions are handled by the backend.
   */
  async function handleApplyBoard() {
    if (workspaceId === null) return;

    setIsApplyingBoard(true);
    setError(null);
    setBoardMessage(null);

    const boardValue = board.trim() || null;

    try {
      const result = await changeBoard(workspaceId, boardValue);
      setBoardMessage(boardValue === null ? 'Board cleared' : 'Board updated successfully');
      applyBoardSnapshots(result.players);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unknown error');
    } finally {
      setIsApplyingBoard(false);
    }
  }

  async function handleChangeMode(nextMode: 4 | 5) {
    if (workspaceId === null) return;

    setIsChangingMode(true);
    setError(null);

    try {
      await changeMode(workspaceId, nextMode);
      setMode(nextMode);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unknown error');
    } finally {
      setIsChangingMode(false);
    }
  }

  return (
    <main>
      <h1>PLO RangeLab</h1>
      {workspaceId === null && !isCreatingWorkspace && error && (
        <section className="workspace-panel">
          <p role="alert">{error}</p>

          <button type="button" onClick={() => void handleCreateWorkspace()}>
            Retry
          </button>
        </section>
      )}
      <section>
        <label htmlFor="mode">Game mode</label>
        {/* Prevent switching PLO modes while player ranges exist
            or a player range operation is in progress. */}
        <select
          id="mode"
          value={mode}
          onChange={(event) => handleChangeMode(Number(event.target.value) as 4 | 5)}
          disabled={
            players.some((player) => player.hasAppliedRange || player.isLoading) ||
            workspaceId === null ||
            isChangingMode
          }
        >
          <option value={4}>PLO4</option>
          <option value={5}>PLO5</option>
        </select>
      </section>
      <BoardInput
        board={board}
        onBoardChange={setBoard}
        onApply={handleApplyBoard}
        disabled={isApplyingBoard || workspaceId === null}
        isLoading={isApplyingBoard}
      />

      {workspaceId !== null && error && <p role="alert">{error}</p>}
      {boardMessage && <p>{boardMessage}</p>}

      <EquityPanel
        hasWorkspace={workspaceId !== null}
        status={equityStatus}
        message={equityMessage}
        error={equityError}
        onCalculate={startEquity}
        onCancel={cancelEquity}
      />

      <section className="players-layout">
        {/* Left column: all player range inputs */}
        <div className="players-layout__ranges">
          <h2>Players</h2>

          {players.map((player, index) => (
            <PlayerRangeInput
              key={index}
              playerId={index}
              range={player.range}
              numberOfHands={player.numberOfHands}
              onRangeChange={(value) => updatePlayer(index, { range: value })}
              onAdd={() => handleAddRange(index)}
              onDelete={() => handleDeleteRange(index)}
              disabled={workspaceId === null || player.isLoading || isChangingMode}
              isLoading={player.isLoading}
              error={player.error}
              hasAppliedRange={player.hasAppliedRange}
            />
          ))}
        </div>

        {/* Right column: only players with applied ranges */}
        <div className="players-layout__filters">
          <h2>Filters</h2>

          {players.map((player, index) =>
            player.hasAppliedRange ? (
              <FilterPanel
                key={index}
                playerId={index}
                filterSnapshot={player.filterSnapshot}
                disabled={workspaceId === null || player.isLoading || isApplyingBoard}
                onAddFilter={addFilter}
                onAddGroup={addGroup}
                onToggleFilterActive={toggleFilterActive}
                onRemoveFilter={removeFilter}
                onClearAllFilters={clearAllFilters}
              />
            ) : null,
          )}
        </div>
      </section>
    </main>
  );
}

export default App;
