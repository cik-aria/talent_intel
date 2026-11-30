// Content globs are relative to the repo root; run via build_tailwind.bat.
module.exports = {
  content: [
    'public/company.html', 'public/directory.html', 'public/profile.html',
    'public/auth.js', 'public/workspace.js', 'public/role-groups.js', 'public/profile-facts.js',
  ],
  theme: { extend: {} },
  plugins: [],
};
