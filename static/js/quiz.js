// static/js/quiz.js
(function() {
  const { useState, useEffect } = React;
  const ReactDOM = window.ReactDOM;

  const OPTION_LETTERS = ['A', 'B', 'C', 'D'];

  // True when an option slot carries visible content.  Option slots beyond
  // the first are optional (issue #1193), so a two- or three-choice question
  // leaves blank slots that must not be rendered as selectable answers —
  // submission rejects a choice pointing at an unpopulated option.  An
  // image-only option (e.g. a diagram) has no text but is still valid.
  function hasOptionContent(html) {
    if (!html) return false;
    // Parse into a detached document purely to inspect the option: parsed
    // nodes are inert (scripts never run) and the document is never
    // inserted into the page.  Hand-rolled tag stripping would be an
    // incomplete sanitization (CodeQL js/incomplete-multi-character-sanitization).
    const doc = new DOMParser().parseFromString(String(html), 'text/html');
    const body = doc.body;
    if (!body) return false;
    if (body.textContent.trim()) return true;
    return Boolean(body.querySelector('img'));
  }

  function Quiz({ questions, initialAnswers }) {
    const [answers, setAnswers] = useState(initialAnswers || {});
    const handleChange = (qnum, choice) => {
      setAnswers(prev => ({ ...prev, [qnum]: choice }));
    };

    const answeredCount = Object.keys(answers).length;
    const total = questions.length;

    useEffect(() => {
      const input = document.getElementById('answers-input');
      if (input) input.value = JSON.stringify(answers);
    }, [answers]);

    return React.createElement(
      React.Fragment,
      null,
      React.createElement(
        'div',
        { className: 'progress mb-3' },
        React.createElement('div', {
          className: 'progress-bar',
          role: 'progressbar',
          style: { width: `${(answeredCount/total)*100}%` },
          'aria-valuenow': answeredCount,
          'aria-valuemin': 0,
          'aria-valuemax': total,
        }),
        React.createElement(
          'span',
          { className: 'ms-2' },
          `${answeredCount} of ${total} answered`
        )
      ),
      questions.map((q, idx) =>
        React.createElement(
          'div',
          {
            key: q.qnum,
            className: `card mb-4 ${answers[q.qnum] ? '' : 'bg-light'}`,
            id: `q-${q.qnum}`,
          },
          React.createElement(
            'div',
            { className: 'card-body' },
            React.createElement(
              'p',
              { className: 'card-text' },
              React.createElement('strong', null, `${idx + 1}. `),
              React.createElement('span', {
                dangerouslySetInnerHTML: { __html: q.question_text },
              })
            ),
            React.createElement(
              'div',
              { className: 'list-group' },
              OPTION_LETTERS
                .filter(opt => hasOptionContent(q[`option_${opt.toLowerCase()}`]))
                .map(opt =>
                  React.createElement(
                    'label',
                    {
                      key: opt,
                      className: 'list-group-item list-group-item-action',
                    },
                    React.createElement('input', {
                      type: 'radio',
                      name: `q_${q.qnum}`,
                      value: opt,
                      className: 'form-check-input me-2',
                      checked: answers[q.qnum] === opt,
                      onChange: () => handleChange(q.qnum, opt),
                    }),
                    React.createElement('span', {
                      dangerouslySetInnerHTML: { __html: q[`option_${opt.toLowerCase()}`] },
                    })
                  )
                )
            ),
          )
        )
      )
    );
  }

  document.addEventListener('DOMContentLoaded', () => {
    // 1) Grab & parse the JSON from the <script> tag
    const script = document.getElementById('questions-data');
    let questions = [];
    try {
      questions = JSON.parse(script.textContent);
    } catch (e) {
      console.error('Could not parse questions JSON:', script.textContent, e);
      return;
    }

    // 2) Optional previously-entered answers (invalid-submit re-render)
    let initialAnswers = {};
    const answersScript = document.getElementById('answers-data');
    if (answersScript) {
      try {
        const raw = JSON.parse(answersScript.textContent);
        if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
          initialAnswers = raw;
        }
      } catch (e) {
        console.error('Could not parse answers JSON:', answersScript.textContent, e);
      }
    }

    // 3) Find the container
    const rootEl = document.getElementById('quiz-root');
    if (!rootEl) return;

    // 4) Use React 18 createRoot API
    const root = ReactDOM.createRoot(rootEl);
    root.render(
      React.createElement(Quiz, { questions, initialAnswers })
    );
  });

})();
