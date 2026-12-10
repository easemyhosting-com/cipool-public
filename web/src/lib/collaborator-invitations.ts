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

export type CollaboratorRole = z.infer<typeof CollaboratorRoleSchema>;
export type InvitationSelection = z.infer<typeof RepositoryIdentitySchema> & z.infer<typeof GrantSchema>;
export type InvitationCandidates = z.infer<typeof InvitationCandidatesSchema>;
export type InvitationPreview = z.infer<typeof InvitationPreviewSchema>;
export type InvitationResults = z.infer<typeof InvitationResultsSchema>;
