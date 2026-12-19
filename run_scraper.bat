@echo off
REM ============================================================
REM  One-click runner for the Facebook lead scraper (v17.1)
REM  Double-click me. Edit the values below to change the search.
REM  No more pasting commands into the black window.
REM ============================================================
cd /d "%~dp0"
chcp 65001 >nul

set QUERY=myshopify.com
set TYPE=posts
set MAX=2
set INSPECT=5
set SCROLLS=3

echo.
echo  Query: "%QUERY%"  (want %MAX% verified leads, max %SCROLLS% scrolls)
echo  Results are saved to the results\ folder.
echo  The Chrome window will move on its own - leave it alone.
echo  Press Ctrl+C here any time to stop. Files are always saved.
echo.

python fb_scraper.py scrape --query "%QUERY%" --type %TYPE% --max %MAX% --inspect-max %INSPECT% --max-scrolls %SCROLLS% %*

echo.
echo ============================ DONE ============================
echo  Look in the results\ folder: newest results_*.json / .txt / .html
echo  Leads are also listed under "PEOPLE FOUND THIS RUN" above.
echo ============================ DONE ============================
pause
