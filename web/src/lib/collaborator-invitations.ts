import { z } from "zod";

export const CollaboratorRoleSchema = z.enum(["read", "write"]);
const RepositoryIdentitySchema = z.object({ repo: z.string(), github_id: z.number().int().positive() });
const GrantSchema = z.object({ repo: z.string(), role: CollaboratorRoleSchema });
export const InvitationCandidatesSchema = z.object({
  recipient: z.string(),
  max_grants: z.number().int().positive(),
  repositories: z.array(RepositoryIdentitySchema.extend({ roles: z.array(CollaboratorRoleSchema) })),
});
export const InvitationPreviewSchema = z.object({
  recipient: z.string(),
  grants: z.array(GrantSchema),
  preview: z.string(),
});
export const InvitationResultsSchema = z.object({
  results: z.array(z.discriminatedUnion("outcome", [
    GrantSchema.extend({ outcome: z.literal("invited"), invitation: z.number().int().positive() }),
    // HTTP 204, then the recipient's permission was verified: access without an invitation (organization member or
    // Enterprise Managed User).
    GrantSchema.extend({ outcome: z.literal("granted") }),
    GrantSchema.extend({ outcome: z.enum(["failed", "unconfirmed", "skipped"]), detail: z.string() }),
  ])),
});
export const UnconfirmedInvitationSchema = z.object({
  batchId: z.string().optional(),
  recipient: z.string().regex(/^(?=.{1,39}$)[a-zA-Z0-9][a-zA-Z0-9-]{0,38}(?:_[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*)?$/i),
  repositories: z.array(z.string().regex(/^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}\/(?!\.{1,2}$)[a-zA-Z0-9_.-]{1,100}$/))
    .min(1).max(5),
});

export type CollaboratorRole = z.infer<typeof CollaboratorRoleSchema>;
export type InvitationSelection = z.infer<typeof RepositoryIdentitySchema> & z.infer<typeof GrantSchema>;
export type InvitationCandidates = z.infer<typeof InvitationCandidatesSchema>;
export type InvitationPreview = z.infer<typeof InvitationPreviewSchema>;
export type InvitationResults = z.infer<typeof InvitationResultsSchema>;
export type UnconfirmedInvitation = z.infer<typeof UnconfirmedInvitationSchema>;

export const UNCONFIRMED_INVITATION_RESULT =
  "CIPool could not confirm the result. Check pending invitations and access in GitHub before retrying.";

export function validateInvitationResults(approved: InvitationPreview, report: InvitationResults): InvitationResults {
  const grantKey = ({ repo, role }: z.infer<typeof GrantSchema>) => JSON.stringify([repo, role]);
  const remaining = new Set(approved.grants.map(grantKey));
  if (report.results.length !== approved.grants.length ||
      !report.results.every((result) => remaining.delete(grantKey(result))) || remaining.size > 0) {
    throw new Error(UNCONFIRMED_INVITATION_RESULT);
  }
  return report;
}
