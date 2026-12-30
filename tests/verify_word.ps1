# Read-only native Word verification of local test files.
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject Word.Application
try {
    $app.Visible = $false
    $app.DisplayAlerts = 0
    $app.AutomationSecurity = 3
    $folder = (Resolve-Path -LiteralPath 'out').Path
    $documents = $app.Documents
    foreach ($code in @('A1','B2','C3','D4')) {
        $path = Join-Path $folder "$code.docx"
        $doc = $documents.Open($path, $false, $true, $false)
        try {
            $doc.Repaginate()
            $pages = $doc.ComputeStatistics(2)
            Write-Output "$code pages=$pages tables=$($doc.Tables.Count)"
            $doc.ExportAsFixedFormat((Join-Path $folder "$code.pdf"),17)
        } finally { $doc.Close(0) }
    }
} finally {
    $app.Quit(0)
    [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($app)
}
