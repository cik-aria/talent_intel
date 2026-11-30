@echo off
rem Regenerates public/tailwind.css (used by company, directory and profile pages).
rem Run after adding or changing Tailwind utility classes in those pages, then bump ?v= on the <link>.
rem Pinned to 3.4.17, the major version the old Play CDN served.
cd /d "%~dp0"
npx --yes tailwindcss@3.4.17 -c tailwind/tailwind.config.js -i tailwind/input.css -o public/tailwind.css --minify
