/**
 * End-to-end coverage for the worldline-history access control — issue #165.
 *
 * `GET /future-gadget-lab/worldline-history` feeds the Dashboard's worldline
 * chart. The *aggregate* numbers it returns are not admin-only (the chart
 * draws them for every signed-in user), but the per-experiment body — name,
 * description, status, creator, collaborators, results — is the very same
 * data the `/lab-experiments` routes gate behind the `Admin` role. Before
 * the fix the handler copied every field of every experiment into the
 * response for any authenticated caller, so a `ReadOnly` tenant user could
 * read the complete experiment corpus through this endpoint.
 *
 * This spec drives the real stack (real Vite build, real FastAPI backend in
 * mock mode, real MSAL mock) and observes the real response — no
 * `cy.intercept` body stubs, only the observe-only alias the repo's E2E
 * rules allow. The identity is chosen with `cy.setMockRole(...)`, which
 * selects the mock account whose server-side role table the backend
 * resolves the caller against:
 *
 *   - "User"  → an account without any app role (the `ReadOnly` tenant
 *               user of the issue's repro steps)
 *   - "Admin" → an account holding the `Admin` app role
 *
 * Two halves of the contract are asserted: the non-admin must not receive
 * the experiment records, and the admin must still receive them (the fix
 * narrows the response, it does not empty it).
 */
describe('Worldline history — experiment records are Admin-only (issue #165)', () => {
  beforeEach(() => {
    cy.on('uncaught:exception', (err) => {
      console.error('Uncaught exception:', err);
      return false;
    });

    // Start from a clean slate: the MSAL mock persists the account id and
    // the auth state under its own keys.
    cy.window().then((win) => {
      win.localStorage.clear();
      win.sessionStorage.clear();
    });
  });

  const signInAndOpenDashboard = () => {
    cy.visit('/');
    cy.get('[data-testid="sign-in-button"]').click();
    cy.get('[data-testid="authenticated-container"]').should('be.visible');
    cy.get('[data-testid="nav-dashboard"]').click();
    cy.get('[data-testid="dashboard-page"]', { timeout: 15000 }).should('be.visible');
  };

  it('gives a ReadOnly user the aggregate history without the experiment records', () => {
    // "User" picks the mock account whose roles are empty — the ReadOnly
    // tenant user from the issue's repro steps.
    cy.setMockRole('User');
    // Observe-only alias: the real backend answers, we only look at it.
    cy.intercept('GET', '**/worldline-history').as('worldlineHistory');

    signInAndOpenDashboard();

    cy.wait('@worldlineHistory', { timeout: 20000 }).then(({ response }) => {
      expect(response.statusCode).to.eq(200);
      const body = response.body;
      expect(body).to.be.an('array');
      expect(body.length).to.be.greaterThan(0);

      // Not one history entry may carry an experiment body.
      body.forEach((state) => {
        expect(state.added_experiment).to.eq(null);
      });

      // ... and none of the admin-only fields may appear anywhere in the
      // response, not even under a different key.
      const raw = JSON.stringify(body);
      expect(raw).to.not.include('"description"');
      expect(raw).to.not.include('"creator_id"');
      expect(raw).to.not.include('"collaborators"');
      expect(raw).to.not.include('"results"');
      expect(raw).to.not.include('"name"');

      // The aggregate numbers are still there — the Dashboard needs them.
      expect(body[0]).to.have.property('current_worldline');
    });

    // The Dashboard still works for a non-admin: the chart is drawn from
    // the aggregate numbers, and the component says out loud that the
    // experiment details are for admins.
    cy.get('[data-testid="worldline-echart"]', { timeout: 20000 }).should('exist');
    cy.get('[data-testid="experiment-details-admin-only"]').should('be.visible');
  });

  it('still gives an Admin the experiment records', () => {
    cy.setMockRole('Admin');
    cy.intercept('GET', '**/worldline-history').as('worldlineHistory');

    signInAndOpenDashboard();

    cy.wait('@worldlineHistory', { timeout: 20000 }).then(({ response }) => {
      expect(response.statusCode).to.eq(200);
      const withBody = response.body.filter((state) => state.added_experiment);
      expect(withBody.length).to.be.greaterThan(0);

      const added = withBody[0].added_experiment;
      expect(added).to.have.property('name');
      expect(added).to.have.property('description');
      expect(added).to.have.property('creator_id');
      expect(added).to.have.property('collaborators');
      expect(added).to.have.property('results');
    });

    // An admin has no reason to see the "admin only" notice.
    cy.get('[data-testid="experiment-details-admin-only"]').should('not.exist');
  });
});
