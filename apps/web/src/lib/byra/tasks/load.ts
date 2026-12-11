/**
 * The page data of the byrå's Uppgifter (src/lib/byra/tasks/load.ts's types). The loader itself is the server's
 * (api.teams.tasks.load, answered by GET /byra/tasks in this shape); the page reads it through byraTasksQuery.
 */
import type { TaskRuleRow, TaskWeek } from "./week";

export interface ByraTaskClient {
  id: string;
  name: string;
}

export interface ByraTaskMember {
  userId: string;
  name: string;
  /** The clients of the list above this member can write for now: the ones a task of theirs can be for, and the ones they can tick. */
  companyIds: string[];
}

/** A rule in force, for the list of recurring tasks and the edit dialog. */
export interface ByraTaskRuleView extends TaskRuleRow {
  companyName: string;
  /** As TaskOccurrence.ownerId: null when the owner no longer reaches the client. */
  ownerId: string | null;
}

export interface ByraTasksPageData {
  /** The signed-in person (on an agent door, the key's user). */
  userId: string;
  team: { id: string; name: string };
  /** ClientOverview['role'] (lib/clients/fetch-client-overview.ts). */
  role: "owner" | "admin" | "member";
  today: string;
  week: TaskWeek;
  rules: ByraTaskRuleView[];
  clients: ByraTaskClient[];
  members: ByraTaskMember[];
  /** Names by user id: the members, and whoever ticked a task shown (also after they left the team). */
  names: Record<string, string>;
  /** False while the database has no task tables yet (the code shipped before its migration). */
  available: boolean;
}
