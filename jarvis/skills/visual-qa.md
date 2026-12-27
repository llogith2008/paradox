---
name: visual-qa
description: Post-render visual inspection loop for PDFs, PPTXs, and websites using AUDIT_DOCUMENT and Vision.
---
# Visual QA Skill
1. Always inspect generated PDFs and PPTXs with `AUDIT_DOCUMENT(path, visual_check=true)` before claiming perfection.
2. Check for clipped text, overlapping elements, duplicate photos, placeholder lines, or contrast issues.
3. Fix any reported issue and re-audit until structural and visual checks pass cleanly.
