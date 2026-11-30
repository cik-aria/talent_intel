/* Groups a person's role into Board / Management / Other. Shared by the Company Directory
   counts and the Talent Directory filter those counts link to, so the two always agree. */
const BOARD_SUBS = new Set(['ned', 'chairman', 'deputy_chairman', 'non_executive_director', 'independent_non_executive_director']);
const OTHER_CATS = new Set(['advisory', 'professional_body', 'government', 'academic', 'committee', 'alternate']);
function roleGroup(r) {
  const cat = r.role_category || '';
  if (cat === 'board' || BOARD_SUBS.has(r.role_subcategory)) return 'board';
  if (cat === 'executive') return 'mgmt';
  if (OTHER_CATS.has(cat)) return 'other';
  // Uncategorised roles: fall back to the title.
  const t = (r.role_title || '').toLowerCase();
  if (/chair|director|board/.test(t)) return 'board';
  if (/chief|ceo|cfo|coo|head|manager|management|leadership|president|officer|secretary|general counsel|partner|actuary/.test(t)) return 'mgmt';
  return 'other';
}
const ROLE_GROUP_LABELS = { board: 'Board', mgmt: 'Management', other: 'Other' };
