.PHONY: demo eval baseline list check clean

demo:            ## Investigate one incident end to end, no API key needed
	@python3 demo.py --incident $(or $(INCIDENT),i01)

list:            ## Show every incident in the eval set and its labeled cause
	@python3 demo.py --list

eval:            ## Score both rankers and gate on regression against baseline
	@python3 eval/harness.py

baseline:        ## Lock current scores as the new baseline
	@python3 eval/harness.py --update-baseline

check: eval      ## What CI runs
	@python3 demo.py --incident i07 | grep -q "No change in the log" \
		&& echo "abstain path ok" \
		|| (echo "abstain path broken: i07 should decline to name a cause"; exit 1)
	@python3 -c "import json,sys; d=json.load(open('eval/dataset.json')); \
		ids={c['id'] for c in d['changes']}; \
		bad=[i['id'] for i in d['incidents'] if i['ground_truth'] and i['ground_truth'] not in ids]; \
		sys.exit('dangling ground_truth: '+str(bad)) if bad else print('dataset ok')"

clean:
	@rm -f corpus.json && find . -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
