import asyncio
import os
from pathlib import Path
import sys
import tempfile
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        sample = Path(temp) / 'sample.txt'
        sample.write_text('needle' + chr(10) + 'tail', encoding='utf-8')
        env = dict(os.environ, FASTSEARCH_ALLOWED_ROOTS=str(Path(temp)/'legacy-root'))
        params = StdioServerParameters(command=sys.executable, args=['-m','fastsearch_mcp'], env=env)
        async with stdio_client(params) as (r,w):
            async with ClientSession(r,w) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {t.name for t in tools} == {'tree','find_files','search_text','count_matches','read_lines','decompile','java_decompile'}
                assert all('MUST use' in t.description for t in tools)
                assert all(len(t.description) < 1000 for t in tools)
                for tool,args in [('tree',{'path':temp}),('find_files',{'path':temp,'pattern':'*.txt'}),('search_text',{'path':str(sample),'pattern':'needle'}),('count_matches',{'path':str(sample),'pattern':'needle'}),('read_lines',{'path':str(sample)})]:
                    result = await session.call_tool(tool,args)
                    assert not result.model_dump(by_alias=True)['isError'], result
                result = await session.call_tool('search_text', {'path':temp, 'pattern':'needle', 'output':'files', 'max_output_chars':1024})
                assert not result.model_dump(by_alias=True)['isError'] and 'sample.txt' in result.content[0].text
                result = await session.call_tool('read_lines', {'path':str(sample), 'start':1, 'end':1, 'count_total':False})
                assert not result.model_dump(by_alias=True)['isError'] and 'has_more=true' in result.content[0].text
                result = await session.call_tool('find_files', {'path':str(Path(__file__).parent), 'pattern':'**/fastsearch_mcp/server.py', 'full_path':True})
                assert not result.model_dump(by_alias=True)['isError'] and 'server.py' in result.content[0].text
                result = await session.call_tool('read_lines', {'path':str(Path(temp)/'missing.txt')})
                assert result.model_dump(by_alias=True)['isError'], result
                assert 'path_missing' in result.content[0].text
                result = await session.call_tool('decompile', {'dll':str(sample)})
                assert result.model_dump(by_alias=True)['isError'] and 'not_dll' in result.content[0].text
                result = await session.call_tool('java_decompile', {'path':str(sample)})
                assert result.model_dump(by_alias=True)['isError'] and 'not_java' in result.content[0].text
        import fastsearch_mcp.decompile as D
        import fastsearch_mcp.java_decompile as J
        assert D.find_ilspycmd() == str(D.BUNDLED), 'bundled ilspycmd missing: ' + D.find_ilspycmd()
        assert J.VINEFLOWER.bundled.is_file() and J.CFR.bundled.is_file(), 'bundled Java decompilers missing'
        print('PASS: seven MCP tools; bundled ilspycmd, Vineflower and CFR; compact rules; files search; fast read; path glob; error flag.')

asyncio.run(main())
