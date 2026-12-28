# Isolated helper validation; captures arguments and never exports or edits a real profile.
[CmdletBinding()]
param([string]$Helper = (Join-Path $PSScriptRoot 'CodexThreadExport-profile-block.v8.ps1'),
      [string]$Overrides = (Join-Path $PSScriptRoot 'CodexExporter-ArchiveOverrides.ps1'))
$ErrorActionPreference = 'Stop'
. $Helper
function Invoke-CodexExporterRaw {
    param([object[]]$ArgumentList)
    $script:Seen = @($ArgumentList | ForEach-Object { [string]$_ })
}
$id = '11111111-2222-4333-8444-555555555555'
$homeOption = 'C:\A directory with spaces\Codex'
function Assert-Forward {
    param([string]$Name, [scriptblock]$Call, [string[]]$Expected)
    $script:Seen = @()
    & $Call
    foreach ($value in $Expected) {
        if ($script:Seen -cnotcontains $value) { throw "$Name did not forward '$value': $script:Seen" }
    }
    if (@($script:Seen | Where-Object { $_ -ceq '--codex-home' }).Count -ne 1) {
        throw "$Name duplicated or dropped custom flags: $script:Seen"
    }
    if ($script:Seen[-2] -cne '--codex-home' -or $script:Seen[-1] -cne $homeOption) {
        throw "$Name changed the last option or a path with spaces: $script:Seen"
    }
}
function Assert-CloudArguments {
    param([string]$Name, [scriptblock]$Call, [string[]]$Expected)
    $script:Seen = @()
    & $Call
    if ($script:Seen.Count -ne $Expected.Count) { throw "$Name changed argument count." }
    for ($i = 0; $i -lt $Expected.Count; $i++) {
        if ($script:Seen[$i] -cne $Expected[$i]) { throw "$Name changed argument $i." }
    }
}
$deepLink = "codex://threads/$($id)?hostId=durable"
$hostedLink = "https://chatgpt.com/local/$id"
$shareKey = 'cx_' + ('a' * 32)
$shareLink = "https://chatgpt.com/s/$shareKey"
$endpoint = 'wss://codex.example.org/'
$cases = @(
    @{ Name='cloud'; Call={ cdx-cloud $id --codex-home $homeOption } },
    @{ Name='cloud web'; Call={ cdx-cloud-web $id --codex-home $homeOption } },
    @{ Name='cloud list'; Call={ cdx-cloud-list --codex-home $homeOption } },
    @{ Name='codex-exporter alias'; Call={ codex-exporter --codex-home $homeOption } },
    @{ Name='help'; Call={ cdx-help --codex-home $homeOption } },
    @{ Name='sessions'; Call={ cdx-sessions --codex-home $homeOption } },
    @{ Name='browse'; Call={ cdx-browse --browse-query 'anchor words' --browse-page-size 5 --codex-home $homeOption } },
    @{ Name='config'; Call={ cdx-config --codex-home $homeOption } },
    @{ Name='tokenizer'; Call={ cdx-tokenizer --codex-home $homeOption } },
    @{ Name='set template'; Call={ cdx-set-template 'codex_{title}.md' --codex-home $homeOption } },
    @{ Name='print template'; Call={ cdx-set-template --codex-home $homeOption } },
    @{ Name='set directory'; Call={ cdx-set-dir 'D:\Exports here' --codex-home $homeOption } },
    @{ Name='choose directory'; Call={ cdx-set-dir --codex-home $homeOption } },
    @{ Name='latest'; Call={ cdx-latest --codex-home $homeOption } },
    @{ Name='latest with mode'; Call={ cdx-latest actions --codex-home $homeOption } },
    @{ Name='list'; Call={ cdx-list $id --codex-home $homeOption } },
    @{ Name='responses'; Call={ cdx-responses $id --codex-home $homeOption } },
    @{ Name='thread'; Call={ cdx-thread $id --since-text 'anchor words' --archive-max-bytes 123456 --codex-home $homeOption } },
    @{ Name='thread clipboard'; Call={ cdx-thread-clip $id --codex-home $homeOption } },
    @{ Name='response'; Call={ cdx-response $id --codex-home $homeOption } },
    @{ Name='response block'; Call={ cdx-response-block $id 2 --codex-home $homeOption } },
    @{ Name='turn'; Call={ cdx-turn $id 2 --codex-home $homeOption } },
    @{ Name='last'; Call={ cdx-last $id 2 --codex-home $homeOption } },
    @{ Name='live'; Call={ cdx-live $id --codex-home $homeOption } },
    @{ Name='batch'; Call={ cdx-batch @($id,'another') --codex-home $homeOption } },
    @{ Name='final'; Call={ cdx-final $id --codex-home $homeOption } },
    @{ Name='message'; Call={ cdx-msg $id 2 --codex-home $homeOption } },
    @{ Name='range'; Call={ cdx-range $id 2 4 --codex-home $homeOption } },
    @{ Name='project'; Call={ cdx-project demo --codex-home $homeOption } },
    @{ Name='audit'; Call={ cdx-audit --codex-home $homeOption } },
    @{ Name='audit project'; Call={ cdx-audit demo --codex-home $homeOption } },
    @{ Name='fast'; Call={ cdx-fast $id --codex-home $homeOption } },
    @{ Name='chatgpt import'; Call={ cdx-chatgpt 'export with spaces.zip' --codex-home $homeOption } },
    @{ Name='since'; Call={ cdx-since $id 'text:anchor words' -Occurrence 2 -ArchiveMaxBytes 123456 --codex-home $homeOption } },
    @{ Name='since text'; Call={ cdx-since-text $id 'literal anchor' --codex-home $homeOption } },
    @{ Name='since turn'; Call={ cdx-since-turn $id 2 --codex-home $homeOption } },
    @{ Name='since id'; Call={ cdx-since-id $id 'native-id' --codex-home $homeOption } },
    @{ Name='since time'; Call={ cdx-since-time $id '2026-11-23T00:00:00Z' --codex-home $homeOption } },
    @{ Name='turn listing'; Call={ cdx-turns $id --codex-home $homeOption } }
)
foreach ($stage in @('base','overrides')) {
    if ($stage -eq 'overrides') { . $Overrides }
    foreach ($case in $cases) { Assert-Forward "$stage $($case.Name)" $case.Call @('--codex-home',$homeOption) }
    Assert-Forward "$stage since anchor and cap" {
        cdx-since $id 'text:anchor words' -Occurrence 2 -ArchiveMaxBytes 123456 --codex-home $homeOption
    } @('--since','text:anchor words','--since-occurrence','2','--archive-max-bytes','123456')
    Assert-Forward "$stage turns" {
        cdx-turns $id --codex-home $homeOption
    } @('--list-turns')
    Assert-Forward "$stage listing controls" {
        cdx-sessions --sort 'project:asc,modified:desc' --sort-order asc --pager auto --page-size 20 --codex-home $homeOption
    } @('--sort','project:asc,modified:desc','--sort-order','asc','--pager','auto','--page-size','20')
    Assert-Forward "$stage turn paging" {
        cdx-turns $id --sort turn:desc --pager never --codex-home $homeOption
    } @('--list-turns','--sort','turn:desc','--pager','never')
    $literalPrompt = 'turn:2; $(literal) "quoted" https://example.org/ Unicode 🧠'
    foreach ($reversed in @($false,$true)) {
        Assert-Forward "$stage typed text order $reversed" {
            if ($reversed) { cdx-since-text $literalPrompt $id -Occurrence 2 -ArchiveMaxBytes 123456 --codex-home $homeOption }
            else { cdx-since-text $id $literalPrompt -Occurrence 2 -ArchiveMaxBytes 123456 --codex-home $homeOption }
        } @('--session-id',$id,'--mode','thread','--since-text',$literalPrompt,'--since-occurrence','2','--archive-max-bytes','123456')
        $sessionPosition = [Array]::IndexOf($script:Seen, '--session-id')
        $textPosition = [Array]::IndexOf($script:Seen, '--since-text')
        if ($script:Seen[$sessionPosition + 1] -cne $id -or $script:Seen[$textPosition + 1] -cne $literalPrompt) {
            throw "$stage typed text selector or session changed"
        }
        if (@($script:Seen | Where-Object { $_ -ceq '--since-text' }).Count -ne 1 -or $script:Seen -ccontains '--since') {
            throw "$stage typed text selector was duplicated or changed to an implicit selector"
        }
    }
    Assert-CloudArguments "$stage cloud bare ID" {
        cdx-cloud $id
    } @('--cloud-thread',$id,'--mode','thread','--tool-outputs','full')
    Assert-CloudArguments "$stage cloud positional batch" {
        cdx-cloud $id $deepLink -CloudEndpoint $endpoint -CloudTokenEnv CODEX_TEST_TOKEN -CloudTimeout 12.5 --since-text $literalPrompt
    } @('--cloud-thread',$id,'--cloud-thread',$deepLink,'--mode','thread','--tool-outputs','full',
        '--cloud-endpoint',$endpoint,'--cloud-token-env','CODEX_TEST_TOKEN','--cloud-timeout','12.5','--since-text',$literalPrompt)
    Assert-CloudArguments "$stage cloud array batch" {
        cdx-cloud @($hostedLink,$shareLink) --last-n-turns 3
    } @('--cloud-thread',$hostedLink,'--cloud-thread',$shareLink,'--mode','thread','--tool-outputs','full','--last-n-turns','3')
    Assert-CloudArguments "$stage cloud browser" {
        cdx-cloud-web $id -CloudProfile $homeOption --cloud-timeout 180
    } @('--cloud-thread',$id,'--cloud-web','--mode','thread','--tool-outputs','full','--cloud-profile',$homeOption,'--cloud-timeout','180')
    Assert-CloudArguments "$stage cloud catalog" {
        cdx-cloud-list -CloudEndpoint $endpoint -CloudTokenEnv CODEX_TEST_TOKEN --json
    } @('--list-cloud','--cloud-endpoint',$endpoint,'--cloud-token-env','CODEX_TEST_TOKEN','--json')
    Assert-Forward "$stage cdx-thread cloud link and named options" {
        cdx-thread $deepLink -CloudEndpoint $endpoint -CloudTokenEnv CODEX_TEST_TOKEN -CloudTimeout 12.5 --since-turn 2 --codex-home $homeOption
    } @('--session-id',$deepLink,'--cloud-endpoint',$endpoint,'--cloud-token-env','CODEX_TEST_TOKEN','--cloud-timeout','12.5','--since-turn','2')
    foreach ($source in @($deepLink,$hostedLink,$shareLink,$shareKey)) {
        Assert-Forward "$stage cloud selector order" {
            cdx-since-text $source $id --codex-home $homeOption
        } @('--session-id',$source,'--since-text',$id)
        if ($script:Seen[[Array]::IndexOf($script:Seen, '--session-id') + 1] -cne $source -or
            $script:Seen[[Array]::IndexOf($script:Seen, '--since-text') + 1] -cne $id) {
            throw "$stage URL or share key swapped with UUID anchor."
        }
    }
    Write-Host "PASS: $stage helper forwarding ($($cases.Count + 16) checks)"
}
Assert-Forward 'Invoke-CodexThreadExport typed selectors' {
    Invoke-CodexThreadExport $id -Mode thread -SinceText 'exact anchor' -SinceOccurrence 2 -ArchiveMaxBytes 512000000 --codex-home $homeOption
} @('--since-text','exact anchor','--since-occurrence','2','--archive-max-bytes','512000000')
Assert-Forward 'Invoke-CodexThreadExport list turns' {
    Invoke-CodexThreadExport $id -ListTurns --codex-home $homeOption
} @('--list-turns')
Assert-Forward 'Invoke defaults since to the full remaining thread' {
    Invoke-CodexThreadExport $id -SinceTurn 2 --codex-home $homeOption
} @('--mode','thread','--since-turn','2')
Assert-Forward 'Invoke defaults raw since to the full remaining thread' {
    Invoke-CodexThreadExport $id --since-id 'exact-id' --codex-home $homeOption
} @('--mode','thread','--since-id','exact-id')
Assert-Forward 'since raw occurrence is preserved' {
    cdx-since $id 'text:anchor words' --since-occurrence 2 --codex-home $homeOption
} @('--since','text:anchor words','--since-occurrence','2')
foreach ($limit in @(16383,512000001)) {
    $script:Seen = @()
    $rejected = $false
    try { cdx-thread $id -ArchiveMaxBytes $limit } catch { $rejected = $true }
    if (-not $rejected -or $script:Seen.Count) { throw "Invalid archive cap $limit reached the invoker." }
}
foreach ($badCall in @({ cdx-cloud-web one two }, { cdx-cloud ' ' }, { cdx-cloud-list -CloudTokenEnv 'invalid name' })) {
    $script:Seen = @()
    $rejected = $false
    try { & $badCall } catch { $rejected = $true }
    if (-not $rejected -or $script:Seen.Count) { throw 'Invalid cloud arguments reached the invoker.' }
}
Write-Host 'PASS: All helper forwarding checks completed without exporting.'
